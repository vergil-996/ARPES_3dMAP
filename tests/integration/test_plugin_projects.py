# -*- coding: utf-8 -*-
"""工程存储与安装、重启、只读登记表和源码探索的集成边界。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import packaging
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.projects import ProjectError, ProjectStore
from tests.support.plugins import manifest_payload

PLUGIN_ID = "int_proj_demo"
OTHER_ID = "int_imported_demo"


def entry_source(marker=None, value="one"):
    lines = [
        "from bandscope.extensions.api import Plugin as Base",
        "",
        "class Plugin(Base):",
        "    def create_panel(self, host):",
        "        return None",
        "",
        "    def value(self):",
        f"        return {value!r}",
    ]
    if marker is not None:
        lines[:0] = [
            "from pathlib import Path",
            f"Path(r'{Path(marker).as_posix()}').write_text('imported', encoding='utf-8')",
            "",
        ]
    return "\n".join(lines) + "\n"


class ProjectIntegrationTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.extensions_root = self.base / "extensions"
        self.projects_root = self.base / "plugin-projects"
        self.store = self.new_store()

    def new_store(self):
        return ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )

    def manager(self):
        manager = PluginManager(root=self.extensions_root)
        self.addCleanup(manager.shutdown)
        return manager

    def create_project(self, plugin_id=PLUGIN_ID, *, entry=None, files=None):
        payload = {
            "entry.py": entry or entry_source(),
            "helper.py": "NAME = 'first'\n",
            "README.md": "# 集成作品\n",
            "icon.svg": "<svg></svg>\n",
        }
        payload.update(files or {})
        return self.store.create(
            plugin_id,
            manifest=manifest_payload(plugin_id, name="集成作品"),
            files=payload,
        )


class ProjectInstallRestartTests(ProjectIntegrationTestCase):
    def test_create_install_modify_reinstall_restart_and_remove_cycle(self):
        info = self.create_project()
        self.assertTrue(self.store.check(PLUGIN_ID).ok)
        manager = self.manager()
        installed = packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertEqual(installed.version, "1.0.0")
        self.assertFalse(installed.bumped)
        self.assertEqual(self.store.list()[0].installed_version, "1.0.0")
        self.assertEqual(self.store.local_source_for(PLUGIN_ID), info.path)

        manager.startup()
        record = manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.instance.value(), "one")
        first_instance = record.instance

        # 修改工程并通过同一安装事务写入新版本。
        self.store.write(
            PLUGIN_ID, "entry.py", entry_source(value="two"),
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        updated = packaging.install_project(info.path, manager=manager, store=self.store)
        self.assertTrue(updated.bumped)
        self.assertEqual(updated.version, "1.0.1")
        self.assertEqual(manager.record(PLUGIN_ID).version, "1.0.1")
        # 当前会话实例保持不变，重启后加载新版本。
        self.assertIs(manager.record(PLUGIN_ID).instance, first_instance)
        self.assertEqual(manager.record(PLUGIN_ID).running_version, "1.0.0")
        self.assertTrue((self.extensions_root / "installed" / PLUGIN_ID / "1.0.0").is_dir())
        manager.shutdown()

        restarted = self.manager()
        restarted.startup()
        record2 = restarted.record(PLUGIN_ID)
        self.assertTrue(record2.ready, record2.load_error)
        self.assertEqual(record2.running_version, "1.0.1")
        self.assertEqual(record2.instance.value(), "two")
        self.assertEqual(self.store.local_source_for(PLUGIN_ID), info.path)
        self.assertEqual(list(self.projects_root.joinpath(".revisions", PLUGIN_ID).iterdir())[0].name, "000001")

        # 恢复较早修订不会改动已安装副本。
        installed_before = (restarted.root / record2.path / "entry.py").read_bytes()
        restored = self.store.restore(PLUGIN_ID, revision=1)
        self.assertEqual(restored.version, "1.0.0")
        self.assertEqual(self.store.read(PLUGIN_ID, "helper.py"), "NAME = 'first'\n")
        self.assertEqual((restarted.root / record2.path / "entry.py").read_bytes(), installed_before)

        # 删除源码不动已安装副本。
        registry_before = (self.extensions_root / "registry.json").read_bytes()
        self.store.remove(PLUGIN_ID)
        self.assertFalse((self.projects_root / PLUGIN_ID).exists())
        self.assertEqual((self.extensions_root / "registry.json").read_bytes(), registry_before)
        self.assertTrue((restarted.root / record2.path).is_dir())
        with self.assertRaises(ProjectError):
            self.store.get(PLUGIN_ID)

    def test_restart_keeps_project_editable_and_findable_without_installed_version(self):
        info = self.store.create(
            PLUGIN_ID,
            name="可继续修改的作品",
            description="重启后仍可编辑",
            files={"entry.py": entry_source(), "helper.py": "NAME = 'a'\n"},
        )
        restarted = self.new_store()
        found = restarted.find("可继续修改")
        self.assertEqual([item.plugin_id for item in found], [PLUGIN_ID])
        self.assertEqual(found[0].installed_version, "")
        result = restarted.write(
            PLUGIN_ID, "helper.py", "NAME = 'b'\n",
            baseline=restarted.digest(PLUGIN_ID, "helper.py"),
        )
        self.assertEqual(result.info.installed_version, "")
        self.assertEqual(len(restarted.revisions(PLUGIN_ID)), 2)


class DiscoveryIsolationTests(ProjectIntegrationTestCase):
    def test_discovery_check_and_packaging_never_import_project_python(self):
        marker = self.base / "import-marker.txt"
        info = self.store.create(
            PLUGIN_ID,
            manifest=manifest_payload(PLUGIN_ID),
            files={"entry.py": entry_source(marker=marker), "helper.py": "X = 1\n"},
        )
        self.assertFalse(marker.exists())
        self.store.list()
        self.store.find("int_proj")
        self.store.get(PLUGIN_ID)
        self.store.read(PLUGIN_ID, "entry.py")
        self.store.digest(PLUGIN_ID)
        self.assertTrue(self.store.check(PLUGIN_ID).ok)
        self.store.revisions(PLUGIN_ID)
        self.store.diff(PLUGIN_ID)
        self.assertFalse(marker.exists())

        external = self.base / "external_import"
        external.mkdir()
        (external / "plugin.json").write_text(
            json.dumps(manifest_payload(OTHER_ID)), encoding="utf-8"
        )
        (external / "entry.py").write_text(entry_source(marker=marker), encoding="utf-8")
        imported = self.store.import_folder(external)
        self.assertEqual(imported.plugin_id, OTHER_ID)
        self.assertFalse(marker.exists())

        archive = packaging.build_package(info.path, self.base / "pkg.bsplugin")
        self.assertTrue(archive.path.is_file())
        self.assertFalse(marker.exists())

    def test_corrupt_registry_keeps_project_operations_working(self):
        self.create_project()
        self.extensions_root.mkdir(parents=True, exist_ok=True)
        (self.extensions_root / "registry.json").write_text("{not json", encoding="utf-8")
        info = self.store.get(PLUGIN_ID)
        self.assertEqual(info.installed_version, "")
        self.assertEqual(len(self.store.list()), 1)
        self.assertTrue(self.store.check(PLUGIN_ID).ok)
        result = self.store.write(
            PLUGIN_ID, "helper.py", "NAME = 'offline'\n",
            baseline=self.store.digest(PLUGIN_ID, "helper.py"),
        )
        self.assertTrue(result.project_digest)
        self.assertIsNone(self.store.local_source_for(PLUGIN_ID))


class ProtocolNoGraphicsTests(unittest.TestCase):
    def test_projects_and_packaging_import_without_qt_or_vtk(self):
        import os
        import subprocess
        import sys

        root = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONPATH=str(root))
        result = subprocess.run(
            [
                sys.executable, "-c",
                "from bandscope.extensions import projects, packaging; import sys; "
                "bad = [m for m in sys.modules if m.split('.')[0] in ('PyQt5', 'vtk', 'vtkmodules')]; "
                "assert not bad, bad",
            ],
            cwd=str(root), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
