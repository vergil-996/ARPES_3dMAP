# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path

from bandscope.kernel import projects
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.trial import TrialManager
from tests.kernel._fixtures import manifest_for, write_legacy_plugin, write_plugin


TRIAL_V1_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _TrialService:
    def health_check(self):
        return True

    def marker(self):
        return "v1"


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("svc.trial", _TrialService(), version="1.0")
"""

TRIAL_V2_SOURCE = TRIAL_V1_SOURCE.replace('return "v1"', 'return "v2"')

INSTALLED_SOURCE = TRIAL_V1_SOURCE.replace('return "v1"', 'return "installed"')


class ProjectStoreTests(unittest.TestCase):
    def test_create_check_read_write_conflict_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "projects")
            info = store.create("p.demo", name="演示工程")
            self.assertTrue(info.complete, info.error)
            self.assertEqual(info.plugin_id, "p.demo")
            self.assertEqual(info.name, "演示工程")
            self.assertIsNotNone(info.manifest)
            self.assertEqual(info.manifest.manifest_version, 2)
            project_dir = info.path
            self.assertTrue((project_dir / "plugin.json").is_file())
            self.assertTrue((project_dir / "entry.py").is_file())
            self.assertEqual(len(store.revisions("p.demo")), 1)
            self.assertTrue(store.check("p.demo").ok)
            with self.assertRaises(projects.ProjectError) as ctx:
                store.create("p.demo")
            self.assertEqual(ctx.exception.code, "exists")

            # 语法错误能被静态检查发现（不要导入插件源码）。
            store.write_file(
                "p.demo", "helper.py", "def broken(:\n    pass\n", baseline_digest=store.digest("p.demo")
            )
            check = store.check("p.demo")
            self.assertFalse(check.ok)
            self.assertTrue(any("语法错误" in item for item in check.problems))
            store.write_file(
                "p.demo", "helper.py", "def ok():\n    return 1\n", baseline_digest=store.digest("p.demo")
            )
            self.assertTrue(store.check("p.demo").ok)

            readme_digest = store.file_digest("p.demo", "README.md")
            with self.assertRaises(projects.ProjectError) as conflict:
                store.write_file("p.demo", "README.md", "# changed\n", baseline_digest="wrong-baseline")
            self.assertEqual(conflict.exception.code, "conflict")
            result = store.write_file("p.demo", "README.md", "# changed\n", baseline_digest=readme_digest)
            self.assertFalse(result.created)
            self.assertEqual(store.read_file("p.demo", "README.md", encoding="utf-8"), "# changed\n")
            self.assertEqual(result.digest, projects.file_sha256(b"# changed\n"))

            project_digest = store.digest("p.demo")
            created = store.write_file("p.demo", "notes.txt", "hello\n", baseline_digest=project_digest)
            self.assertTrue(created.created)

            # 外部直接改动文件后，旧基线必须被拒绝。
            (project_dir / "README.md").write_text("external edit\n", encoding="utf-8", newline="\n")
            with self.assertRaises(projects.ProjectError) as external:
                store.write_file("p.demo", "README.md", "# overwrite\n", baseline_digest=result.project_digest)
            self.assertEqual(external.exception.code, "conflict")
            self.assertIn("current_file_digest", external.exception.details)
            self.assertEqual(store.read_file("p.demo", "README.md", encoding="utf-8"), "external edit\n")

            diff = store.diff("p.demo")
            self.assertIn("external edit", diff)

            with self.assertRaises(projects.ProjectError) as delete_conflict:
                store.delete_file("p.demo", "notes.txt", baseline_digest="bad")
            self.assertEqual(delete_conflict.exception.code, "conflict")
            store.delete_file("p.demo", "notes.txt", baseline_digest=store.file_digest("p.demo", "notes.txt"))
            self.assertNotIn("notes.txt", store.list_files("p.demo"))

            # 基线路径拒绝路径穿越。
            with self.assertRaises(projects.ProjectError) as traversal:
                store.write_file("p.demo", "../escape.py", "x")
            self.assertEqual(traversal.exception.code, "invalid")

    def test_revisions_capped_at_50_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "projects")
            store.create("p.rev")
            for index in range(55):
                store.write_file("p.rev", "counter.txt", f"value={index}\n")
            revisions = store.revisions("p.rev")
            self.assertEqual(len(revisions), 50)
            self.assertGreater(revisions[-1].revision, 50)
            revision_dirs = list((Path(tmp) / "projects" / projects.REVISIONS_DIRNAME / "p.rev").iterdir())
            self.assertEqual(len(revision_dirs), 50)
            self.assertNotIn("000001", [item.name for item in revision_dirs])
            target = revisions[-2]
            store.restore("p.rev", target.revision)
            restored_text = store.read_file("p.rev", "counter.txt", encoding="utf-8")
            self.assertEqual(restored_text, "value=53\n")
            self.assertEqual(len(store.revisions("p.rev")), 50)

    def test_import_folder_copies_atomically_and_rejects_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = write_plugin(
                base / "source",
                "p.imported",
                directory="original_dir",
                version="0.2.0",
                extra_files={"README.md": "# imported\n"},
            )
            store = projects.ProjectStore(base / "projects")
            result = store.import_folder(source)
            self.assertEqual(result.plugin_id, "p.imported")
            self.assertTrue(result.path.is_dir())
            self.assertTrue((result.path / "entry.py").is_file())
            self.assertTrue(source.is_dir(), "导入不得移动或删除原目录")
            self.assertEqual(store.read_file("p.imported", "README.md", encoding="utf-8"), "# imported\n")
            self.assertTrue(store.check("p.imported").ok)
            with self.assertRaises(projects.ProjectError) as ctx:
                store.import_folder(source)
            self.assertEqual(ctx.exception.code, "exists")

            legacy = write_legacy_plugin(base / "legacy", "legacy.import", api_version=2)
            with self.assertRaises(projects.ProjectError) as legacy_ctx:
                store.import_folder(legacy)
            self.assertEqual(legacy_ctx.exception.code, "legacy_api_unsupported")

            reserved = write_plugin(base / "reserved", "builtin.evil")
            with self.assertRaises(projects.ProjectError) as reserved_ctx:
                store.import_folder(reserved)
            self.assertEqual(reserved_ctx.exception.code, "reserved")

    def test_check_does_not_import_plugin_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "projects")
            store.create("p.static")
            store.write_file(
                "p.static",
                "entry.py",
                "raise RuntimeError('check must not import plugin code')\n",
            )
            check = store.check("p.static")
            self.assertTrue(check.ok, check.problems)
            self.assertTrue(store.list_files("p.static"))


class TrialManagerTests(unittest.TestCase):
    def _make_project(self, root: Path, plugin_id: str, entry_source: str) -> projects.ProjectInfo:
        store = projects.ProjectStore(root)
        info = store.create(plugin_id)
        store.write_file(plugin_id, "entry.py", entry_source, baseline_digest=store.digest(plugin_id))
        return store.get(plugin_id)

    def test_trial_load_reload_restore_previous_and_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = self._make_project(base / "projects", "p.trial", TRIAL_V1_SOURCE)
            kernel = KernelRuntime(data_root=base / "data")
            trials = TrialManager(kernel, trial_root=base / "trials")
            try:
                first = trials.load(project.path)
                self.assertTrue(first.ok, first.message)
                self.assertTrue(first.status.active)
                self.assertNotEqual(first.status.working_copy.resolve(), project.path.resolve())
                self.assertTrue(first.status.working_copy.is_dir())
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")
                active = kernel.active_instance("p.trial")
                self.assertIsNotNone(active)
                self.assertTrue(active.is_trial)

                # 原工程被修改不影响隔离副本；重载读取新内容并保留上一份副本。
                (project.path / "entry.py").write_text(TRIAL_V2_SOURCE, encoding="utf-8")
                second = trials.reload("p.trial")
                self.assertTrue(second.ok, second.message)
                self.assertTrue(second.reloaded)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v2")
                self.assertTrue(second.status.rollback_available)

                restored = trials.restore_previous("p.trial")
                self.assertTrue(restored.ok, restored.message)
                self.assertTrue(restored.restored_previous)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")
                self.assertFalse(restored.status.rollback_available)

                status_before = trials.status("p.trial")
                self.assertTrue(status_before.active)
                ended = trials.end("p.trial")
                self.assertTrue(ended.ok, ended.message)
                self.assertIsNone(kernel.active_instance("p.trial"))
                self.assertFalse(trials.status("p.trial").active)
                self.assertIsNone(kernel.services.lookup("svc.trial"))
            finally:
                kernel.shutdown()

    def test_trial_static_failure_and_digest_mismatch_keep_old_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = self._make_project(base / "projects", "p.trial.guard", TRIAL_V1_SOURCE)
            kernel = KernelRuntime(data_root=base / "data")
            trials = TrialManager(kernel, trial_root=base / "trials")
            try:
                first = trials.load(project.path)
                self.assertTrue(first.ok, first.message)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")

                mismatch = trials.reload("p.trial.guard", confirmed_content_sha256="deadbeef")
                self.assertFalse(mismatch.ok)
                self.assertEqual(mismatch.code, "content_changed")
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")

                # 破坏工程清单：静态检查失败，旧实例继续运行。
                (project.path / "plugin.json").write_text("{broken", encoding="utf-8")
                failed = trials.reload("p.trial.guard")
                self.assertFalse(failed.ok)
                self.assertEqual(failed.code, "manifest_invalid")
                self.assertIsNotNone(kernel.active_instance("p.trial.guard"))
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")
            finally:
                trials.end_all()
                kernel.shutdown()

    def test_trial_replaces_installed_instance_and_restores_it_on_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            kernel = KernelRuntime(data_root=base / "data")
            trials = TrialManager(kernel, trial_root=base / "trials")
            try:
                installed_dir = write_plugin(
                    base / "installed",
                    "p.replace",
                    directory="p_replace",
                    provides=["svc.trial"],
                    entry_source=INSTALLED_SOURCE,
                )
                from bandscope.contracts.plugin import PluginOrigin
                from bandscope.kernel import discovery, manifest

                loaded = manifest.load_manifest_dir(installed_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
                kernel.activate_manifest(loaded.manifest, installed_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "installed")
                installed_instance = kernel.active_instance("p.replace")
                self.assertFalse(installed_instance.is_trial)

                project = self._make_project(base / "projects", "p.replace", TRIAL_V1_SOURCE)
                result = trials.load(project.path)
                self.assertTrue(result.ok, result.message)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")
                self.assertTrue(kernel.active_instance("p.replace").is_trial)

                ended = trials.end("p.replace")
                self.assertTrue(ended.ok, ended.message)
                active = kernel.active_instance("p.replace")
                self.assertIsNotNone(active)
                self.assertFalse(active.is_trial)
                self.assertEqual(kernel.services.lookup("svc.trial").marker(), "installed")
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
