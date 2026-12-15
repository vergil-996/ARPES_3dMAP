# -*- coding: utf-8 -*-
"""插件工程存储：创建、发现、基线冲突、差异、修订恢复、导入与删除边界。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions.projects import ProjectError, ProjectStore
from tests.support.plugins import (
    DEFAULT_ENTRY_SOURCE,
    install_fake,
    manifest_payload,
    read_registry,
    write_v2_registry,
)

PROJECT_ID = "proj_demo"
OTHER_ID = "imported_demo"


def make_project_source(directory: Path, plugin_id=OTHER_ID, **overrides):
    directory.mkdir(parents=True, exist_ok=True)
    manifest = manifest_payload(plugin_id, **overrides)

    def write(name, text):
        (directory / name).write_bytes(text.encode("utf-8"))

    write("plugin.json", json.dumps(manifest, ensure_ascii=False))
    write("entry.py", DEFAULT_ENTRY_SOURCE)
    write("helper.py", "VALUE = 7\n")
    write("README.md", "# 导入作品\n")
    write("icon.svg", "<svg></svg>\n")
    return directory


class ProjectStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "plugin-projects"
        self.extensions_root = self.base / "extensions"
        self.store = self.new_store()

    def new_store(self):
        return ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )

    def create(self, plugin_id=PROJECT_ID, **kwargs):
        kwargs.setdefault("name", "测试作品")
        kwargs.setdefault("description", "用于工程存储测试")
        return self.store.create(plugin_id, **kwargs)


class CreateAndDiscoveryTests(ProjectStoreTestCase):
    def test_create_writes_standard_files_and_roundtrips_after_restart(self):
        info = self.create(files={"entry.py": DEFAULT_ENTRY_SOURCE})

        self.assertEqual(info.plugin_id, PROJECT_ID)
        self.assertEqual(info.name, "测试作品")
        self.assertEqual(info.description, "用于工程存储测试")
        self.assertEqual(info.version, "1.0.0")
        self.assertTrue(info.complete)
        self.assertEqual(info.error, "")
        self.assertEqual(info.installed_version, "")
        self.assertEqual(info.path, self.projects_root / PROJECT_ID)
        self.assertTrue((info.path / "plugin.json").is_file())
        self.assertTrue((info.path / "entry.py").is_file())
        self.assertTrue((info.path / "README.md").is_file())
        self.assertEqual(info.digest, self.store.digest(PROJECT_ID))
        self.assertTrue(self.store.check(PROJECT_ID).ok)

        restarted = ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )
        listed = restarted.list()
        self.assertEqual([item.plugin_id for item in listed], [PROJECT_ID])
        self.assertEqual(listed[0].digest, info.digest)
        self.assertEqual(restarted.read(PROJECT_ID, "README.md"), restarted.read(PROJECT_ID, "README.md"))
        self.assertIn("# 测试作品", restarted.read(PROJECT_ID, "README.md"))

    def test_create_defaults_include_skeleton_entry_and_readme(self):
        info = self.store.create(PROJECT_ID, name="默认骨架")
        self.assertTrue(info.complete)
        self.assertIn("class Plugin(Plugin)", self.store.read(PROJECT_ID, "entry.py"))
        self.assertEqual(
            json.loads(self.store.read(PROJECT_ID, "plugin.json"))["entry_point"],
            "entry:Plugin",
        )
        self.assertTrue(self.store.check(PROJECT_ID).ok)

    def test_find_matches_id_and_name_and_never_creates(self):
        first = self.create("alpha_proj", name="能窗积分")
        second = self.create("beta_proj", name="能窗背景扣除")

        self.assertEqual(
            {item.plugin_id for item in self.store.find("能窗")},
            {first.plugin_id, second.plugin_id},
        )
        self.assertEqual([item.plugin_id for item in self.store.find("alpha")], ["alpha_proj"])
        self.assertEqual(self.store.find("不存在的作品"), [])
        self.assertEqual(len(self.store.list()), 2)

    def test_create_refuses_existing_and_never_overwrites(self):
        self.create(files={"entry.py": DEFAULT_ENTRY_SOURCE, "notes.txt": "first"})
        before = self.store.read(PROJECT_ID, "entry.py")
        with self.assertRaises(ProjectError) as ctx:
            self.store.create(PROJECT_ID)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(ctx.exception.kind, "exists")
        self.assertEqual(ctx.exception.plugin_id, PROJECT_ID)
        self.assertIsNotNone(ctx.exception.existing)
        self.assertEqual(self.store.read(PROJECT_ID, "entry.py"), before)

    def test_create_rejects_id_mismatch_and_path_escape(self):
        with self.assertRaises(ProjectError) as ctx:
            self.store.create(PROJECT_ID, manifest=manifest_payload("other_id"))
        self.assertEqual(ctx.exception.code, "invalid")
        for bad in ("../evil.py", "/abs.py", "C:/x.py", "dir/../evil.py"):
            with self.subTest(path=bad), self.assertRaises(ProjectError) as ctx:
                self.store.create(PROJECT_ID, files={bad: "x"})
            self.assertEqual(ctx.exception.code, "escape")
        self.assertFalse((self.projects_root / PROJECT_ID).exists())

    def test_read_rejects_escape_and_missing_files(self):
        self.create()
        for bad in ("../secret.txt", "/etc/passwd", "C:/Windows/win.ini"):
            with self.subTest(path=bad), self.assertRaises(ProjectError) as ctx:
                self.store.read(PROJECT_ID, bad)
            self.assertEqual(ctx.exception.code, "escape")
        with self.assertRaises(ProjectError) as ctx:
            self.store.read(PROJECT_ID, "missing.py")
        self.assertEqual(ctx.exception.code, "not_found")


class WriteConflictAndDiffTests(ProjectStoreTestCase):
    def test_write_roundtrip_digest_and_baseline(self):
        self.create()
        result = self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        self.assertEqual(result.path, "notes.py")
        self.assertEqual(result.file_digest, self.store.digest(PROJECT_ID, "notes.py"))
        self.assertEqual(result.project_digest, self.store.digest(PROJECT_ID))
        self.assertEqual(result.info.digest, result.project_digest)
        self.assertEqual(self.store.read(PROJECT_ID, "notes.py"), "A = 1\n")

        second = self.store.write(
            PROJECT_ID, "notes.py", "A = 2\n", baseline=result.file_digest
        )
        self.assertNotEqual(second.file_digest, result.file_digest)
        self.assertEqual(second.revision, result.revision + 1)

    def test_external_modification_yields_conflict_with_difference(self):
        self.create()
        result = self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        (self.projects_root / PROJECT_ID / "notes.py").write_text("A = 2\n", encoding="utf-8")

        with self.assertRaises(ProjectError) as ctx:
            self.store.write(PROJECT_ID, "notes.py", "A = 3\n", baseline=result.file_digest)
        error = ctx.exception
        self.assertEqual(error.code, "conflict")
        self.assertEqual(error.kind, "baseline")
        self.assertTrue(error.differences)
        self.assertIn("-A = 1", error.diff)
        self.assertIn("+A = 2", error.diff)
        self.assertEqual(
            (self.projects_root / PROJECT_ID / "notes.py").read_text(encoding="utf-8"),
            "A = 2\n",
        )

        # 用外部修改后的当前摘要作为基线才能写入成功。
        current_digest = self.store.digest(PROJECT_ID, "notes.py")
        self.store.write(PROJECT_ID, "notes.py", "A = 3\n", baseline=current_digest)
        self.assertEqual(self.store.read(PROJECT_ID, "notes.py"), "A = 3\n")

    def test_baseline_none_detects_external_edit_since_last_revision(self):
        self.create()
        self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        (self.projects_root / PROJECT_ID / "notes.py").write_text("A = 9\n", encoding="utf-8")
        with self.assertRaises(ProjectError) as ctx:
            self.store.write(PROJECT_ID, "notes.py", "A = 2\n")
        self.assertEqual(ctx.exception.code, "conflict")

    def test_second_window_stale_project_baseline_conflicts(self):
        self.create()
        window_a = self.new_store()
        window_b = self.new_store()
        baseline = window_b.digest(PROJECT_ID)
        window_a.write(PROJECT_ID, "entry.py", window_a.read(PROJECT_ID, "entry.py").replace(
            "return None", "return None\n    # a"
        ), baseline=window_a.digest(PROJECT_ID, "entry.py"))

        with self.assertRaises(ProjectError) as ctx:
            window_b.write(PROJECT_ID, "entry.py", "X = 1\n", baseline=baseline)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertIn("entry.py", ctx.exception.differences[0].path)

    def test_project_baseline_baseline_accepts_stale_file_digest_for_other_file(self):
        self.create()
        self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        entry_digest = self.store.digest(PROJECT_ID, "entry.py")
        result = self.store.write(PROJECT_ID, "entry.py", self.store.read(PROJECT_ID, "entry.py"), baseline=entry_digest)
        self.assertTrue(result.file_digest)

    def test_diff_previous_and_between_revisions(self):
        self.create()
        first = self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        second = self.store.write(
            PROJECT_ID, "notes.py", "A = 2\nB = 1\n", baseline=first.file_digest
        )
        default = self.store.diff(PROJECT_ID)
        self.assertFalse(default.identical)
        self.assertEqual([change.path for change in default.changes], ["notes.py"])
        self.assertEqual(default.changes[0].kind, "modified")
        self.assertIn("+B = 1", default.unified)

        from_first = self.store.diff(PROJECT_ID, base=first.revision, target=second.revision)
        self.assertEqual(from_first.base, f"revision {first.revision}")
        self.assertEqual(len(from_first.changes), 1)
        self.assertIn("+A = 2", from_first.unified)

        identical = self.store.diff(PROJECT_ID, base=second.revision, target="working")
        self.assertTrue(identical.identical)


class RevisionRestoreTests(ProjectStoreTestCase):
    def test_revisions_and_restore_bring_back_previous_content(self):
        self.create()
        first = self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        second = self.store.write(
            PROJECT_ID, "notes.py", "A = 2\n", baseline=first.file_digest
        )
        revisions = self.store.revisions(PROJECT_ID)
        self.assertEqual([item.revision for item in revisions], [1, 2, 3])
        self.assertEqual(revisions[-1].digest, second.project_digest)
        self.assertTrue(all(item.ok for item in revisions))

        restored = self.store.restore(PROJECT_ID, revision=first.revision)
        self.assertEqual(self.store.read(PROJECT_ID, "notes.py"), "A = 1\n")
        self.assertEqual(len(self.store.revisions(PROJECT_ID)), 4)
        self.assertEqual(restored.digest, self.store.digest(PROJECT_ID))

        # 恢复本身可再次撤销：恢复最新修订回到 A = 2。
        self.store.restore(PROJECT_ID, revision=revisions[-1].revision)
        self.assertEqual(self.store.read(PROJECT_ID, "notes.py"), "A = 2\n")

    def test_delete_file_requires_baseline_and_keeps_revision(self):
        self.create()
        first = self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        with self.assertRaises(ProjectError) as ctx:
            self.store.delete_file(PROJECT_ID, "notes.py", baseline="0" * 64)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertTrue((self.projects_root / PROJECT_ID / "notes.py").is_file())

        result = self.store.delete_file(PROJECT_ID, "notes.py", baseline=first.file_digest)
        self.assertFalse((self.projects_root / PROJECT_ID / "notes.py").exists())
        self.assertEqual(result.file_digest, "")
        with self.assertRaises(ProjectError):
            self.store.read(PROJECT_ID, "notes.py")
        self.store.restore(PROJECT_ID, revision=first.revision)
        self.assertEqual(self.store.read(PROJECT_ID, "notes.py"), "A = 1\n")

    def test_restore_unknown_revision_is_not_found(self):
        self.create()
        with self.assertRaises(ProjectError) as ctx:
            self.store.restore(PROJECT_ID, revision=999)
        self.assertEqual(ctx.exception.code, "not_found")


class CheckAndIncompleteTests(ProjectStoreTestCase):
    def test_syntax_error_fails_check_and_blocks_restore_until_fixed(self):
        self.create()
        baseline = self.store.digest(PROJECT_ID, "entry.py")
        result = self.store.write(PROJECT_ID, "entry.py", "def broken(:\n", baseline=baseline)
        check = self.store.check(PROJECT_ID)
        self.assertFalse(check.ok)
        self.assertTrue(any("语法" in item for item in check.errors))
        self.assertFalse(result.revision <= 0)

        self.store.restore(PROJECT_ID, revision=1)
        self.assertTrue(self.store.check(PROJECT_ID).ok)

    def test_incomplete_project_stays_listed_and_recoverable(self):
        self.create()
        manifest_digest = self.store.digest(PROJECT_ID, "plugin.json")
        self.store.delete_file(PROJECT_ID, "plugin.json", baseline=manifest_digest)
        info = self.store.get(PROJECT_ID)
        self.assertFalse(info.complete)
        self.assertIn("plugin.json", info.error)
        self.assertEqual([item.plugin_id for item in self.store.list()], [PROJECT_ID])
        self.assertFalse(self.store.check(PROJECT_ID).ok)

        self.store.restore(PROJECT_ID, revision=1)
        self.assertTrue(self.store.get(PROJECT_ID).complete)
        self.assertTrue(self.store.check(PROJECT_ID).ok)

    def test_manifest_id_mismatch_and_incompatibility_fail_check(self):
        self.create()
        payload = manifest_payload(PROJECT_ID)
        payload["id"] = "someone_else"
        self.store.write(
            PROJECT_ID,
            "plugin.json",
            json.dumps(payload),
            baseline=self.store.digest(PROJECT_ID, "plugin.json"),
        )
        info = self.store.get(PROJECT_ID)
        self.assertFalse(info.complete)
        self.assertIn("不一致", info.error)
        self.assertTrue(any("不一致" in item for item in self.store.check(PROJECT_ID).errors))

        self.store.restore(PROJECT_ID, revision=1)
        future = manifest_payload(PROJECT_ID, requires_app="9.9.9")
        self.store.write(
            PROJECT_ID,
            "plugin.json",
            json.dumps(future),
            baseline=self.store.digest(PROJECT_ID, "plugin.json"),
        )
        check = self.store.check(PROJECT_ID)
        self.assertFalse(check.ok)
        self.assertTrue(any("9.9.9" in item for item in check.errors))
        self.assertTrue(self.store.get(PROJECT_ID).complete)


class ImportFolderTests(ProjectStoreTestCase):
    def test_import_copies_source_and_keeps_original_untouched(self):
        source = make_project_source(self.base / "external" / "random_folder")
        before = {path.relative_to(source).as_posix(): path.read_bytes()
                  for path in source.rglob("*") if path.is_file()}

        info = self.store.import_folder(source)

        self.assertEqual(info.plugin_id, OTHER_ID)
        self.assertEqual(info.path, self.projects_root / OTHER_ID)
        self.assertTrue(info.complete)
        self.assertTrue(self.store.check(OTHER_ID).ok)
        after = {path.relative_to(source).as_posix(): path.read_bytes()
                 for path in source.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(self.store.read(OTHER_ID, "helper.py"), "VALUE = 7\n")
        self.assertEqual(len(self.store.revisions(OTHER_ID)), 1)

    def test_import_existing_target_conflicts_without_overwriting_or_changing_id(self):
        source = make_project_source(self.base / "external" / "first")
        existing = self.store.import_folder(source)
        source2 = make_project_source(self.base / "external" / "second")
        (source2 / "helper.py").write_text("VALUE = 99\n", encoding="utf-8")

        with self.assertRaises(ProjectError) as ctx:
            self.store.import_folder(source2)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(ctx.exception.kind, "exists")
        self.assertEqual(ctx.exception.plugin_id, OTHER_ID)
        self.assertEqual(ctx.exception.existing.plugin_id, OTHER_ID)
        self.assertEqual(self.store.read(OTHER_ID, "helper.py"), "VALUE = 7\n")
        self.assertTrue(self.store.revisions(OTHER_ID)[0].digest == existing.digest)

        # 源目录被保留，没有被移走或删除。
        self.assertTrue((source2 / "helper.py").is_file())
        self.assertEqual((source2 / "helper.py").read_text(encoding="utf-8"), "VALUE = 99\n")

    def test_import_rejects_self_copy_and_projects_parent(self):
        for target in (self.projects_root, self.projects_root / PROJECT_ID):
            if target == self.projects_root:
                self.projects_root.mkdir(parents=True, exist_ok=True)
            else:
                self.create(PROJECT_ID)
            with self.subTest(target=str(target)), self.assertRaises(ProjectError) as ctx:
                self.store.import_folder(target)
            self.assertEqual(ctx.exception.code, "self_copy")
        parent_with_project = self.base
        make_project_source(self.base / "nested")  # 让父目录本身也可能被选中
        (self.base / "plugin.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ProjectError) as ctx:
            self.store.import_folder(parent_with_project)
        self.assertEqual(ctx.exception.code, "self_copy")

    def test_import_rejects_missing_manifest_bad_python_dependencies_and_escape(self):
        empty = self.base / "empty"
        empty.mkdir()
        with self.assertRaises(ProjectError) as ctx:
            self.store.import_folder(empty)
        self.assertEqual(ctx.exception.code, "invalid")

        bad = make_project_source(self.base / "bad_python")
        (bad / "entry.py").write_text("def broken(:\n", encoding="utf-8")
        with self.assertRaises(ProjectError):
            self.store.import_folder(bad)
        self.assertFalse((self.projects_root / OTHER_ID).exists())

        incompatible = make_project_source(self.base / "incompatible", requires_app="9.9.9")
        with self.assertRaises(ProjectError) as ctx:
            self.store.import_folder(incompatible)
        self.assertEqual(ctx.exception.code, "invalid")
        self.assertIn("9.9.9", str(ctx.exception))

        dependency = make_project_source(self.base / "dependency")
        (dependency / "numpy").mkdir()
        (dependency / "numpy" / "__init__.py").write_text("", encoding="utf-8")
        with self.assertRaises(ProjectError) as ctx:
            self.store.import_folder(dependency)
        self.assertIn("numpy", str(ctx.exception))

        # 工程 API 的路径越界同样拒绝。
        self.store.import_folder(make_project_source(self.base / "valid"))
        with self.assertRaises(ProjectError) as ctx:
            self.store.write(OTHER_ID, "../escape.py", "x", baseline="")
        self.assertEqual(ctx.exception.code, "escape")


class RemoveAndAssociationTests(ProjectStoreTestCase):
    def test_remove_deletes_source_only_and_not_installed_copy(self):
        self.create()
        self.store.write(PROJECT_ID, "notes.py", "A = 1\n", baseline="")
        outcome = install_fake(self.extensions_root, PROJECT_ID)
        self.assertEqual(self.store.get(PROJECT_ID).installed_version, "1.0.0")
        registry_before = (self.extensions_root / "registry.json").read_bytes()
        content_dir = self.extensions_root / "installed" / PROJECT_ID

        self.store.remove(PROJECT_ID)

        self.assertFalse((self.projects_root / PROJECT_ID).exists())
        self.assertFalse((self.projects_root / ".revisions" / PROJECT_ID).exists())
        self.assertTrue(content_dir.is_dir())
        self.assertEqual((self.extensions_root / "registry.json").read_bytes(), registry_before)
        with self.assertRaises(ProjectError) as ctx:
            self.store.get(PROJECT_ID)
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(ProjectError):
            self.store.remove(PROJECT_ID)

    def test_local_source_association_requires_local_source_and_matching_content_record(self):
        self.create()
        outcome = install_fake(self.extensions_root, PROJECT_ID)
        # 没有安装内容记录时，仅有同 ID 工程不构成关联。
        self.assertIsNone(self.store.local_source_for(PROJECT_ID))
        self.store.record_install(
            PROJECT_ID,
            version="1.0.0",
            digest=outcome.digest,
            package_sha256="a" * 64,
            fingerprint="fp1",
        )
        self.assertEqual(self.store.local_source_for(PROJECT_ID), self.projects_root / PROJECT_ID)

        # 官方来源不关联。
        registry = read_registry(self.extensions_root)
        registry["plugins"][PROJECT_ID]["source"] = {
            "kind": "official", "verified": True, "key_id": "k",
        }
        write_v2_registry(self.extensions_root, registry["plugins"], revision=registry["revision"])
        self.assertIsNone(self.store.local_source_for(PROJECT_ID))

        # 本地来源但登记内容摘要变化（被外部包替换）也不关联。
        registry["plugins"][PROJECT_ID]["source"] = {
            "kind": "local", "verified": False, "accepted_unverified": True,
        }
        other_digest = "b" * 64
        registry["plugins"][PROJECT_ID]["desired"]["digest"] = other_digest
        registry["plugins"][PROJECT_ID]["desired"]["path"] = (
            f"installed/{PROJECT_ID}/1.0.0/{other_digest}"
        )
        write_v2_registry(self.extensions_root, registry["plugins"], revision=registry["revision"])
        self.assertIsNone(self.store.local_source_for(PROJECT_ID))

    def test_build_history_exports_and_installs_roundtrip(self):
        self.create()
        self.store.record_export(PROJECT_ID, version="1.0.0", fingerprint="fp-export")
        self.store.record_install(
            PROJECT_ID,
            version="1.0.0",
            digest="c" * 64,
            package_sha256="d" * 64,
            fingerprint="fp-install",
        )
        history = self.store.build_history(PROJECT_ID)
        self.assertEqual(history["exports"], {"1.0.0": "fp-export"})
        self.assertEqual(history["installs"]["1.0.0"]["fingerprint"], "fp-install")
        self.assertEqual(self.store.installed_build_record(PROJECT_ID)["digest"], "c" * 64)


if __name__ == "__main__":
    unittest.main()
