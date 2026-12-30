# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
    @staticmethod
    def initial_manifest(pid, entry="entry:CustomPlugin"):
        return json.dumps(dict(manifest_version=2, id=pid, name="新建作品", version="0.2.0",
                               api_version="2.0", requires_app=">=2.3.0,<3.0.0", entry_point=entry,
                               description="测试", action_access={"version":1, "actions":{}}),
                          ensure_ascii=False)

    def test_initial_revision_contains_only_requested_manifest_and_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "work")
            for pid, entry in (("first", "entry:NewTool"), ("nested", "pkg.widget:Panel")):
                content = self.initial_manifest(pid, entry)
                folder = store.root / pid
                actual = []
                write = projects._atomic_write

                def check_stage(path, data):
                    if path.relative_to(store.root).parts[0].startswith(".create-"):
                        self.assertFalse(folder.exists())
                        actual.append(path.name)
                    return write(path, data)

                with patch.object(projects, "_atomic_write", check_stage):
                    result = store.create_from_manifest(pid, content)
                self.assertEqual(actual.count("plugin.json"), 1)
                self.assertEqual(result.revision, 1)
                self.assertEqual(store.revisions(pid)[0].digest, result.project_digest)
                self.assertEqual(store.file_digest(pid, "plugin.json"), result.digest)
                self.assertEqual(store.read_file(pid, "plugin.json"), content.encode("utf8"))
                module, symbol = entry.split(":")
                rel = module.replace(".", "/") + ".py"
                self.assertIn("class " + symbol + "(BandScopePlugin):", (folder / rel).read_text("utf8"))
                self.assertEqual(set(store.list_files(pid)), {"plugin.json", rel, "README.md"})
                self.assertTrue(store.check(pid).ok)
                with self.assertRaises(projects.ProjectError) as exc:
                    store.create_from_manifest(pid, content)
                self.assertEqual(exc.exception.code, "exists")
                self.assertEqual(len(store.revisions(pid)), 1)

    def test_initial_failure_cannot_publish_a_partial_tree_or_erase_competitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "work")
            folder = store.root / "first"
            content = self.initial_manifest("first")
            write = projects._atomic_write

            def disk_full(path, data):
                if path.name == "entry.py":
                    raise OSError("controlled write failure")
                return write(path, data)

            with patch.object(projects, "_atomic_write", disk_full), self.assertRaises(projects.ProjectError):
                store.create_from_manifest("first", content)
            self.assertFalse(folder.exists())
            self.assertFalse(list(store.root.iterdir()))

            def competing_write(path, data):
                if path.name == "plugin.json":
                    folder.mkdir()
                    (folder / "other.txt").write_bytes(b"other")
                return write(path, data)

            with patch.object(projects, "_atomic_write", competing_write), self.assertRaises(projects.ProjectError):
                store.create_from_manifest("first", content)
            self.assertEqual((folder / "other.txt").read_bytes(), b"other")
            self.assertEqual(list(folder.iterdir()), [folder / "other.txt"])
            self.assertFalse(store.revisions("first"))

    def test_snapshot_failure_after_new_project_is_an_uncertain_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = projects.ProjectStore(Path(tmp) / "work")
            content = self.initial_manifest("first")
            with patch.object(store, "_write_index", side_effect=OSError("index full")), \
                    self.assertRaises(projects.ProjectError) as exc:
                store.create_from_manifest("first", content)
            self.assertEqual(exc.exception.code, "write_unknown")
            self.assertTrue(exc.exception.details["executed"])
            self.assertFalse(exc.exception.details["retryable"])
            self.assertEqual(store.read_file("first", "plugin.json"), content.encode("utf8"))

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

    def test_draft_publish_rechecks_authority_and_does_not_replace_concurrent_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = write_plugin(base / "source", "draft.copy")
            store = projects.ProjectStore(base / "projects")
            target = store.root / "draft.copy"

            def revoke():
                self.assertFalse(target.exists())
                raise PermissionError("grant withdrawn")

            with self.assertRaises(PermissionError):
                store.import_folder(source, before_publish=revoke)
            self.assertEqual(list(store.root.iterdir()), [])

            def create_other():
                target.mkdir()
                (target / "keep").write_text("other session", encoding="utf8")

            with self.assertRaises(projects.ProjectError) as conflict:
                store.import_folder(source, before_publish=create_other)
            self.assertEqual(conflict.exception.code, "exists")
            self.assertEqual(list(store.root.iterdir()), [target])
            self.assertEqual((target / "keep").read_text(encoding="utf8"), "other session")
            self.assertTrue((source / "plugin.json").is_file())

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

    def test_failed_third_trial_restores_second_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pid = "p.recovery"
            project = self._make_project(base / "projects", pid, TRIAL_V1_SOURCE)
            kernel = KernelRuntime(data_root=base / "data")
            self.addCleanup(kernel.shutdown)
            trials = TrialManager(kernel)
            manifest_path = project.path / "plugin.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

            def update(version, entry):
                manifest["version"] = version
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                (project.path / "entry.py").write_text(entry, encoding="utf-8")

            update("0.1.0", TRIAL_V1_SOURCE)
            self.assertTrue(trials.load(project.path).ok)
            update("0.2.0", TRIAL_V2_SOURCE)
            good = trials.reload(pid)
            self.assertTrue(good.ok)
            update("0.3.0", TRIAL_V2_SOURCE + "        raise ValueError('failed trial')\n")
            failed = trials.reload(pid)
            self.assertFalse(failed.ok)
            self.assertTrue(failed.restored_previous)
            self.assertEqual(failed.status, trials.status(pid))
            self.assertEqual(failed.status.version, "0.2.0")
            self.assertEqual(failed.status.content_sha256, good.status.content_sha256)
            self.assertEqual(kernel.active_instance(pid).version, "0.2.0")
            self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v2")
            self.assertEqual(json.loads(manifest_path.read_text(encoding="utf-8"))["version"], "0.3.0")
            self.assertTrue(trials.restore_previous(pid).ok)
            self.assertFalse(trials.restore_previous(pid).ok)
            self.assertEqual(kernel.services.lookup("svc.trial").marker(), "v1")
            self.assertFalse(trials.status(pid).failure)
            trials.end(pid)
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
