# -*- coding: utf-8 -*-
"""打包服务的集成链路：导出、干净环境重导入并加载、版本提升跨重启持久化。"""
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
from bandscope.extensions.plugin_manager import PluginManager, inspect_archive
from bandscope.extensions.projects import ProjectStore
from tests.support.plugins import install_synthetic, manifest_payload

PLUGIN_ID = "int_pack_demo"


def plugin_entry(value="v1"):
    return "\n".join([
        "from bandscope.extensions.api import Plugin as Base",
        "",
        "class Plugin(Base):",
        "    def create_panel(self, host):",
        "        return None",
        "",
        "    def value(self):",
        f"        return {value!r}",
        "",
    ])


def write_file(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_bytes(str(data).encode("utf-8"))


class PackagingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.extensions_root = self.base / "extensions"
        self.projects_root = self.base / "plugin-projects"
        self.store = ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )

    def _source_folder(self, plugin_id=PLUGIN_ID):
        source = self.base / "external" / plugin_id
        write_file(source / "plugin.json", json.dumps(manifest_payload(plugin_id), ensure_ascii=False))
        write_file(source / "entry.py", plugin_entry())
        write_file(source / "helper.py", "VALUE = 1\n")
        write_file(source / "README.md", "# 分享作品\n")
        write_file(source / "ui/panel.png", b"\x89PNG\r\n\x1a\nfake")
        # 私有内容：不能进入对外分享的包。
        write_file(source / ".env", "TOKEN=secret\n")
        write_file(source / "credentials.json", json.dumps({"token": "secret"}))
        write_file(source / "data/sample.npz", b"data")
        write_file(source / "conversations/chat.json", json.dumps([{"role": "user"}]))
        write_file(source / "server.key", "PRIVATE KEY")
        write_file(source / ".git/config", "[core]\n")
        write_file(source / "__pycache__/entry.cpython-312.pyc", b"\x00")
        return source

    def _manager(self, root=None):
        manager = PluginManager(root=root or self.extensions_root)
        self.addCleanup(manager.shutdown)
        return manager

    def test_exported_package_installs_and_loads_in_clean_root(self):
        source = self._source_folder()
        exported = packaging.export_project(source, self.base / "share")
        self.assertEqual(exported.version, "1.0.0")
        self.assertFalse(exported.bumped)
        self.assertFalse(Path(str(exported.path) + ".sig").exists())

        with zipfile.ZipFile(exported.path) as archive:
            names = set(archive.namelist())
            stamps = {item.date_time for item in archive.infolist()}
        self.assertEqual(names, {
            "plugin.json", "entry.py", "helper.py", "README.md", "ui/panel.png",
        })
        self.assertEqual(stamps, {packaging.ZIP_ENTRY_TIMESTAMP})

        clean_root = self.base / "clean_extensions"
        outcome = install_synthetic(exported.path, root=clean_root, app_version=APP_VERSION)
        self.assertEqual(outcome.manifest.plugin_id, PLUGIN_ID)
        self.assertEqual(outcome.manifest.version, "1.0.0")
        manager = self._manager(clean_root)
        manager.startup()
        record = manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.instance.value(), "v1")
        self.assertEqual(record.source.get("kind"), "local")
        self.assertFalse(record.source.get("verified"))
        manifest, _prefix = inspect_archive(exported.path)
        self.assertEqual(manifest.plugin_id, PLUGIN_ID)

    def test_repeat_export_is_reproducible_and_bump_survives_restart(self):
        source = self._source_folder()
        for path in source.rglob("*"):
            if path.is_file():
                os.utime(path, (1_600_000_000, 1_600_000_000))
        first = packaging.export_project(source, self.base / "out_a")
        for path in source.rglob("*"):
            if path.is_file():
                os.utime(path, (1_700_000_000, 1_700_000_000))
        second = packaging.export_project(source, self.base / "out_b")
        self.assertEqual(first.version, "1.0.0")
        self.assertEqual(first.package_sha256, second.package_sha256)
        self.assertEqual(first.path.read_bytes(), second.path.read_bytes())

        # 修改内容后导出：补丁版本提升，并写回 plugin.json；重启后仍保持提升后的版本。
        write_file(source / "entry.py", plugin_entry("v2"))
        bumped = packaging.export_project(source, self.base / "out_c")
        self.assertTrue(bumped.bumped)
        self.assertEqual(bumped.version, "1.0.1")
        self.assertEqual(bumped.previous_version, "1.0.0")
        manifest = json.loads((source / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.0.1")
        with zipfile.ZipFile(bumped.path) as archive:
            self.assertIn("1.0.1", archive.read("plugin.json").decode("utf-8"))
            self.assertNotIn(".bandscope-builds.json", archive.namelist())
        stable = packaging.export_project(source, self.base / "out_d")
        self.assertEqual(stable.version, "1.0.1")
        self.assertFalse(stable.bumped)

    def test_managed_project_install_bump_survives_restart_and_keeps_old_content(self):
        info = self.store.create(
            PLUGIN_ID,
            manifest=manifest_payload(PLUGIN_ID),
            files={"entry.py": plugin_entry("one"), "helper.py": "V = 1\n"},
        )
        manager = self._manager()
        first = packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertEqual(first.version, "1.0.0")
        manager.startup()
        self.assertEqual(manager.record(PLUGIN_ID).instance.value(), "one")
        manager.shutdown()

        self.store.write(
            PLUGIN_ID, "entry.py", plugin_entry("two"),
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        # 模拟重启后的新管理器和“新窗口”的 ProjectStore 实例。
        restarted_store = ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )
        manager2 = self._manager()
        second = packaging.install_project(
            info.path, manager=manager2, store=restarted_store
        )
        self.assertTrue(second.bumped)
        self.assertEqual(second.version, "1.0.1")
        self.assertEqual(
            restarted_store.installed_build_record(PLUGIN_ID)["version"], "1.0.1"
        )
        self.assertTrue(
            (self.extensions_root / "installed" / PLUGIN_ID / "1.0.0").is_dir()
        )

        manager3 = self._manager()
        manager3.startup()
        record = manager3.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.running_version, "1.0.1")
        self.assertEqual(record.instance.value(), "two")
        self.assertEqual(restarted_store.local_source_for(PLUGIN_ID), info.path)

    def test_install_update_while_plugin_running_keeps_current_instance_until_restart(self):
        info = self.store.create(
            PLUGIN_ID,
            manifest=manifest_payload(PLUGIN_ID),
            files={"entry.py": plugin_entry("one"), "helper.py": "V = 1\n"},
        )
        manager = self._manager()
        packaging.install_project(info.path, manager=manager, store=self.store)
        manager.startup()
        running = manager.record(PLUGIN_ID).instance
        self.assertEqual(running.value(), "one")

        self.store.write(
            PLUGIN_ID, "entry.py", plugin_entry("two"),
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        updated = packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertEqual(updated.version, "1.0.1")
        record = manager.record(PLUGIN_ID)
        self.assertIs(record.instance, running)
        self.assertEqual(record.running_version, "1.0.0")
        self.assertEqual(record.version, "1.0.1")
        manager.shutdown()

        next_manager = self._manager()
        next_manager.startup()
        self.assertEqual(next_manager.record(PLUGIN_ID).instance.value(), "two")


if __name__ == "__main__":
    unittest.main()
