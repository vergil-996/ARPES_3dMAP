# -*- coding: utf-8 -*-
"""共享打包服务：白名单、固定条目时间、重开验包、私有内容排除、版本提升、导出与安装。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import packaging
from bandscope.extensions.api import PluginError
from bandscope.extensions.plugin_manager import (
    InstallSource,
    PluginManager,
    inspect_archive,
)
from bandscope.extensions.plugin_store import PluginStore, compute_content_digest
from bandscope.extensions.projects import ProjectError, ProjectStore
from tests.support.plugins import (
    DEFAULT_ENTRY_SOURCE,
    install_synthetic,
    manifest_payload,
    read_registry,
    write_v2_registry,
)

PLUGIN_ID = "pack_service_demo"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_file(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_bytes(str(data).encode("utf-8"))


class PackagingTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.extension_root = self.base / "extensions"
        self.projects_root = self.base / "plugin-projects"
        self.store = ProjectStore(
            root=self.projects_root,
            extension_root=self.extension_root,
            app_version=APP_VERSION,
        )

    def make_project(self, plugin_id=PLUGIN_ID, *, files=None, manifest=None, version="1.0.0"):
        payload = manifest or manifest_payload(plugin_id, version=version)
        combined = {
            "entry.py": DEFAULT_ENTRY_SOURCE,
            "helper.py": "VALUE = 1\n",
            "README.md": "# 打包测试\n",
            "ui/panel.png": b"\x89PNG\r\n\x1a\nfake",
            "ui/style.qss": "QLabel { color: white; }\n",
            "docs/notes.txt": "notes\n",
            "assets/ignored.bin": b"\x00\x01\x02",
            "data/sample.npz": b"not a real npz",
            "notes.csv": "x,y\n1,2\n",
            ".env": "SECRET=1\n",
            ".env.local": "SECRET=2\n",
            "credentials.json": json.dumps({"token": "secret"}),
            "secrets.txt": "top secret\n",
            "server.key": "PRIVATE KEY",
            "certs/cert.pem": "CERT",
            "conversations/chat.json": json.dumps([{"role": "user"}]),
            "history/session-1.json": json.dumps({"messages": []}),
            "revisions/1/plugin.json": "{}",
            "revisions/1/entry.py": DEFAULT_ENTRY_SOURCE,
            "local.machine.json": "{}",
            "local.local.json": "{}",
            "icon.svg": "<svg></svg>\n",
        }
        raw_extras = {
            ".git/config": "[core]\n",
            "__pycache__/entry.cpython-312.pyc": b"\x00",
            ".bandscope-builds.json": json.dumps({"exports": {"1.0.0": "fp"}}),
        }
        overrides = dict(files or {})
        if "plugin.json" in overrides:
            payload = json.loads(overrides.pop("plugin.json"))
        for key, value in overrides.items():
            if key.startswith((".git/", "__pycache__")) or key == ".bandscope-builds.json":
                raw_extras[key] = value
            else:
                combined[key] = value
        info = self.store.create(plugin_id, manifest=payload, files=combined)
        for key, value in raw_extras.items():
            write_file(info.path / key, value)
        return info

    def manager(self, root=None):
        manager = PluginManager(root=root or self.extension_root)
        self.addCleanup(manager.shutdown)
        return manager


class BuildPackageTests(PackagingTestCase):
    def test_whitelist_exclusions_fixed_timestamps_and_reproducible_digest(self):
        info = self.make_project()
        for path in info.path.rglob("*"):
            if path.is_file():
                os.utime(path, (1_600_000_000, 1_600_000_000))

        first = packaging.build_package(info.path, self.base / "out_a")
        second = packaging.build_package(info.path, self.base / "out_b")

        self.assertEqual(first.path.name, f"BandScope-{PLUGIN_ID}-1.0.0.bsplugin")
        self.assertEqual(sha256(first.path), sha256(second.path))
        self.assertEqual(first.package_sha256, sha256(first.path))
        self.assertEqual(first.files, second.files)
        expected = {"plugin.json", "entry.py", "helper.py", "README.md", "ui/panel.png",
                    "ui/style.qss", "docs/notes.txt", "icon.svg"}
        self.assertEqual(set(first.files), expected)

        with zipfile.ZipFile(first.path) as archive:
            names = archive.namelist()
            stamps = {entry.date_time for entry in archive.infolist()}
            modes = {(entry.external_attr >> 16) & 0o777 for entry in archive.infolist()}
        self.assertEqual(set(names), expected)
        self.assertEqual(stamps, {packaging.ZIP_ENTRY_TIMESTAMP})
        self.assertEqual(modes, {0o644})
        for forbidden in ("sample.npz", "chat.json", ".env", "credentials.json", "server.key",
                          "cert.pem", "ignored.bin", "session-1.json", ".git", "__pycache__",
                          ".bandscope-builds.json", "notes.csv", "secrets.txt"):
            self.assertFalse(any(forbidden in name for name in names), forbidden)

        manifest = packaging.verify_archive(first.path, app_version=APP_VERSION)
        self.assertEqual(manifest.plugin_id, PLUGIN_ID)
        self.assertEqual(manifest.version, "1.0.0")

    def test_archive_entry_order_matches_historical_windows_packaging(self):
        info = self.make_project()
        result = packaging.build_package(info.path, self.base / "ordered")

        with zipfile.ZipFile(result.path) as archive:
            names = archive.namelist()

        self.assertEqual(
            names,
            ["docs/notes.txt", "entry.py", "helper.py", "icon.svg",
             "plugin.json", "README.md", "ui/panel.png", "ui/style.qss"],
        )

    def test_verify_archive_rejects_tampered_or_extra_content(self):
        info = self.make_project()
        result = packaging.build_package(info.path, self.base / "out.bsplugin")
        tampered = self.base / "tampered.bsplugin"
        with zipfile.ZipFile(result.path) as source, zipfile.ZipFile(tampered, "w") as target:
            for name in source.namelist():
                data = source.read(name)
                if name == "helper.py":
                    data = b"VALUE = 999\n"
                target.writestr(name, data)
        # 重开得到的包内容摘要与打包结果一致。
        with zipfile.ZipFile(result.path) as archive:
            packaged = {name: archive.read(name) for name in archive.namelist()}
        self.assertEqual(packaging.content_digest(packaged), result.content_digest)
        files = self.store.read_files(PLUGIN_ID)
        selected = {name: data for name, data in files.items() if packaging._is_packaged_relative(name)}
        self.assertEqual(
            packaging.verify_archive(result.path, expected_files=selected).plugin_id, PLUGIN_ID
        )
        # 预期内容不一致时拒绝。
        with self.assertRaises(packaging.BuildError):
            packaging.verify_archive(result.path, expected_files={**selected, "helper.py": b"changed"})
        # 篡改后的包缺入口或清单时重开失败。
        broken = self.base / "broken.bsplugin"
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("plugin.json", "{}")
        with self.assertRaises(packaging.BuildError):
            packaging.verify_archive(broken)

    def test_build_refuses_incompatible_manifest(self):
        info = self.make_project(files={"plugin.json": json.dumps(
            manifest_payload(PLUGIN_ID, requires_app="9.9.9")
        )})
        with self.assertRaises(packaging.BuildError) as ctx:
            packaging.build_package(info.path, self.base / "bad")
        self.assertIn("9.9.9", str(ctx.exception))

    def test_build_rejects_bundled_dependency_directory(self):
        info = self.make_project(files={"numpy/__init__.py": "X = 1\n"})
        with self.assertRaises(packaging.BuildError) as ctx:
            packaging.build_package(info.path, self.base / "bad")
        self.assertIn("numpy", str(ctx.exception))


class ExportVersionTests(PackagingTestCase):
    def test_export_reuses_version_when_unchanged_and_bumps_patch_on_change(self):
        info = self.make_project()
        out = self.base / "exports"
        first = packaging.export_project(info.path, out, store=self.store)
        self.assertEqual(first.version, "1.0.0")
        self.assertEqual(first.previous_version, "1.0.0")
        self.assertFalse(first.bumped)
        self.assertEqual(first.path.name, f"BandScope-{PLUGIN_ID}-1.0.0.bsplugin")
        self.assertFalse(Path(str(first.path) + ".sig").exists())

        again = packaging.export_project(info.path, out / "copy", store=self.store)
        self.assertEqual(again.version, "1.0.0")
        self.assertFalse(again.bumped)
        self.assertEqual(first.package_sha256, again.package_sha256)

        current = self.store.write(
            PLUGIN_ID, "helper.py", "VALUE = 2\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        changed = packaging.export_project(info.path, out, store=self.store)
        self.assertTrue(changed.bumped)
        self.assertEqual(changed.version, "1.0.1")
        self.assertEqual(changed.previous_version, "1.0.0")
        self.assertEqual(changed.path.name, f"BandScope-{PLUGIN_ID}-1.0.1.bsplugin")
        manifest = json.loads(self.store.read(PLUGIN_ID, "plugin.json"))
        self.assertEqual(manifest["version"], "1.0.1")
        self.assertEqual(len(self.store.revisions(PLUGIN_ID)), current.revision + 1)

        # 重开导出的包：内容与当前工程修订完全一致，版本是提升后的 1.0.1。
        reopened_manifest, files = packaging._read_archive_files(changed.path)
        self.assertEqual(reopened_manifest.version, "1.0.1")
        self.assertEqual(files["helper.py"], b"VALUE = 2\n")
        self.assertEqual(packaging.content_fingerprint(files),
                         packaging.content_fingerprint(
                             {name: data for name, data in self.store.read_files(PLUGIN_ID).items()
                              if packaging._is_packaged_relative(name)}
                         ))
        self.assertEqual(packaging.verify_archive(changed.path, app_version=APP_VERSION).version, "1.0.1")

        stable = packaging.export_project(info.path, out / "stable", store=self.store)
        self.assertEqual(stable.version, "1.0.1")
        self.assertFalse(stable.bumped)

        self.store.write(
            PLUGIN_ID, "helper.py", "VALUE = 3\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        second_change = packaging.export_project(info.path, out, store=self.store)
        self.assertEqual(second_change.version, "1.0.2")
        self.assertTrue(second_change.bumped)
        self.assertEqual(second_change.previous_version, "1.0.1")

    def test_export_removes_stale_signature_sidecar(self):
        info = self.make_project()
        target = self.base / "stale.bsplugin"
        Path(str(target) + ".sig").write_text("{}", encoding="utf-8")
        result = packaging.export_project(info.path, target, store=self.store)
        self.assertEqual(result.path, target)
        self.assertFalse(Path(str(target) + ".sig").exists())

    def test_export_unmanaged_directory_tracks_history_in_sidecar(self):
        source = self.base / "loose_project"
        write_file(source / "plugin.json", json.dumps(manifest_payload(PLUGIN_ID)))
        write_file(source / "entry.py", DEFAULT_ENTRY_SOURCE)
        write_file(source / "helper.py", "VALUE = 1\n")

        first = packaging.export_project(source, self.base / "loose_out1")
        self.assertEqual(first.version, "1.0.0")
        self.assertFalse(first.bumped)
        state = json.loads((source / ".bandscope-builds.json").read_text(encoding="utf-8"))
        self.assertIn("1.0.0", state["exports"])

        write_file(source / "helper.py", "VALUE = 2\n")
        second = packaging.export_project(source, self.base / "loose_out2")
        self.assertEqual(second.version, "1.0.1")
        self.assertTrue(second.bumped)
        manifest = json.loads((source / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.0.1")
        # 侧车文件不会进入包。
        with zipfile.ZipFile(second.path) as archive:
            self.assertNotIn(".bandscope-builds.json", archive.namelist())

    def test_existing_exported_package_same_version_different_content_triggers_bump(self):
        source = self.base / "loose_project"
        write_file(source / "plugin.json", json.dumps(manifest_payload(PLUGIN_ID)))
        write_file(source / "entry.py", DEFAULT_ENTRY_SOURCE)
        write_file(source / "helper.py", "VALUE = 1\n")
        target = self.base / "same.bsplugin"
        packaging.export_project(source, target, store=None)
        # 清掉侧车历史后仍能从现有输出包识别同版本内容变化。
        (source / ".bandscope-builds.json").unlink()
        write_file(source / "helper.py", "VALUE = 9\n")
        result = packaging.export_project(source, target, store=None)
        self.assertTrue(result.bumped)
        self.assertEqual(result.version, "1.0.1")


class InstallProjectTests(PackagingTestCase):
    def test_install_uses_transaction_and_bumps_version_on_change(self):
        info = self.make_project()
        manager = self.manager()
        seen = []
        result = packaging.install_project(
            info.path, manager=manager, store=self.store, confirm=lambda plan: seen.append(plan) or True
        )
        self.assertEqual(result.version, "1.0.0")
        self.assertFalse(result.bumped)
        self.assertEqual(seen[0].version, "1.0.0")
        self.assertFalse(seen[0].bumped)
        record = manager.record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.version, "1.0.0")
        self.assertEqual(record.digest, result.digest)
        self.assertEqual(record.source.get("kind"), "local")
        self.assertFalse(record.source.get("verified"))
        self.assertEqual(record.source.get("accepted_unverified"), True)
        content_dir = manager.root / record.path
        self.assertEqual(compute_content_digest(content_dir), result.digest)
        self.assertEqual(self.store.local_source_for(PLUGIN_ID), info.path)

        # 内容变化：下一次安装提升补丁版本，并重新核对包内容与当前修订。
        self.store.write(
            PLUGIN_ID, "helper.py", "VALUE = 2\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        seen.clear()
        updated = packaging.install_project(
            info.path, manager=manager, store=self.store, confirm=lambda plan: seen.append(plan) or True
        )
        self.assertTrue(updated.bumped)
        self.assertEqual(updated.version, "1.0.1")
        self.assertEqual(updated.previous_version, "1.0.0")
        self.assertEqual(seen[0].version, "1.0.1")
        self.assertEqual(seen[0].existing_version, "1.0.0")
        record = manager.record(PLUGIN_ID)
        self.assertEqual(record.version, "1.0.1")
        self.assertEqual(record.digest, updated.digest)
        self.assertEqual(record.digest, compute_content_digest(manager.root / record.path))
        self.assertEqual(json.loads(self.store.read(PLUGIN_ID, "plugin.json"))["version"], "1.0.1")

        # 未变化时重用版本，不重复提升。
        unchanged = packaging.install_project(
            info.path, manager=manager, store=self.store, confirm=lambda plan: True
        )
        self.assertEqual(unchanged.version, "1.0.1")
        self.assertFalse(unchanged.bumped)

    def test_install_cancel_does_not_mutate_registry_or_project_version(self):
        info = self.make_project()
        manager = self.manager()
        packaging.install_project(info.path, manager=manager, store=self.store)
        self.store.write(
            PLUGIN_ID, "helper.py", "VALUE = 2\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        with self.assertRaises(ProjectError) as ctx:
            packaging.install_project(
                info.path, manager=manager, store=self.store, confirm=lambda plan: False
            )
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertEqual(manager.record(PLUGIN_ID).version, "1.0.0")
        self.assertEqual(json.loads(self.store.read(PLUGIN_ID, "plugin.json"))["version"], "1.0.0")

    def test_install_refuses_official_downgrade_until_confirmed(self):
        info = self.make_project()
        manager = self.manager()
        packaging.install_project(info.path, manager=manager, store=self.store)
        registry = read_registry(manager.root)
        registry["plugins"][PLUGIN_ID]["source"] = {
            "kind": "official", "verified": True, "key_id": "test-key",
            "package_sha256": None,
        }
        write_v2_registry(manager.root, registry["plugins"], revision=registry["revision"] + 1)
        self.store.write(
            PLUGIN_ID, "helper.py", "VALUE = 5\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        with self.assertRaises(packaging.BuildError) as ctx:
            packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertIn("官方", str(ctx.exception))
        # 允许覆盖官方来源后可以安装，来源转回本地未验证。
        result = packaging.install_project(
            info.path, manager=manager, store=self.store,
            allow_downgrade=True, confirm=lambda plan: plan.downgrade_required,
        )
        self.assertTrue(result.bumped)
        self.assertEqual(manager.record(PLUGIN_ID).source.get("kind"), "local")

    def test_install_while_sandbox_trial_record_becomes_installed_and_keeps_trial_instance(self):
        info = self.make_project()
        manager = self.manager()
        from bandscope.extensions.api import PluginRecord

        sentinel = object()
        trial_record = PluginRecord(
            plugin_id=PLUGIN_ID,
            version="0.9.0",
            origin="sandbox",
            running=True,
            instance=sentinel,
        )
        manager.records[PLUGIN_ID] = trial_record
        result = packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertEqual(result.version, "1.0.0")
        # 安装后记录立即转为正式安装通道（插件管理可见、可关联源码），但当前窗口
        # 继续保留原来的试用实例。
        self.assertIs(trial_record.instance, sentinel)
        self.assertEqual(trial_record.origin, "installed")
        self.assertEqual(trial_record.version, "1.0.0")
        self.assertEqual(trial_record.digest, result.digest)
        self.assertEqual(trial_record.source.get("kind"), "local")
        state = PluginStore(manager.root).read_state()
        self.assertIn(PLUGIN_ID, state.entries)

    def test_exported_package_reimports_through_existing_installer(self):
        info = self.make_project()
        exported = packaging.export_project(info.path, self.base / "share", store=self.store)
        manifest, _prefix = inspect_archive(exported.path)
        self.assertEqual(manifest.plugin_id, PLUGIN_ID)

        clean_root = self.base / "clean_extensions"
        outcome = install_synthetic(exported.path, root=clean_root, app_version=APP_VERSION)
        self.assertEqual(outcome.manifest.plugin_id, PLUGIN_ID)
        self.assertEqual(outcome.manifest.version, "1.0.0")
        self.assertEqual(outcome.digest, exported.content_digest)
        content_dir = clean_root / "installed" / PLUGIN_ID / "1.0.0" / outcome.digest
        self.assertEqual(compute_content_digest(content_dir), exported.content_digest)

        clean_manager = PluginManager(root=clean_root)
        self.addCleanup(clean_manager.shutdown)
        clean_manager.startup()
        record = clean_manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.running_version, "1.0.0")


if __name__ == "__main__":
    unittest.main()
