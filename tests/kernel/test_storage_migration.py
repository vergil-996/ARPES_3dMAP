"""Storage relocation with synthetic, disposable profiles."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bandscope.kernel.plugin_store import PluginStore
from bandscope.kernel.projects import ProjectStore
from bandscope.kernel.storage_migration import StorageMigration


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def mark(root, char):
    return write(root / ".bandscope-root.json", json.dumps({"id": char * 32, "kind": "data"}).encode())


class StorageMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.state = self.base / "account"
        self.old = self.base / "原数据"
        self.old.mkdir()
        self.new = self.base / "新位置"
        self.migration = StorageMigration(self.state)

    def relocate(self):
        return self.migration.migrate(self.old, self.new)["id"]

    def test_read_only_preflight_and_old_data_layout(self):
        data = [
            "settings/builtin.shell.json", "kernel/config.json", "kernel/quarantine.json",
            "kernel/action-access.json", "agent/skills/abc/SKILL.md", "derived/样品.npz",
            "plugin-data/builtin.agent/sessions/history.json",
            "plugin-data/builtin.agent/sessions-recovery/recovered.json",
            "plugin-data/builtin.agent/project_groups.json",
            "plugin-data/builtin.export/blender_project_index.json",
            "plugin-data/demo.plugin/data.json", "plugins/plugins-index.json",
            "plugins/plugins-index.json.meta", "plugins/plugins-index.json.sig",
        ]
        caches = [
            "updates/BandScope-2.0.5-Windows-x64-NVIDIA-Setup.exe",
            "plugin-data/builtin.updates/downloads/official-1234/p.bsplugin",
            "logs/blender-export-a.log", "trials/draft/x.py", "plugins/lock", "plugins/staging/x",
        ]
        unknown = [
            "agent/sessions/older.json", "extensions/x/plugin.json",
            "plugin-projects/mine/entry.py", "other/input.mat", "settings/broken.tmp",
        ]
        for rel in data + caches + unknown:
            write(self.old / rel, b"{}")
        preview = self.migration.prepare(self.old, self.new)
        self.assertEqual(preview["bytes"], len(data) * 2)
        self.assertEqual(preview["cache_bytes"], len(caches) * 2)
        self.assertEqual(preview["unknown_count"], len(unknown))
        self.assertEqual(self.migration.history(), [])
        self.assertFalse(self.new.exists())
        self.assertFalse(self.state.exists())
        marker = mark(self.new, "b")
        migration_id = self.relocate()
        self.assertTrue(marker.exists())
        self.assertFalse((self.old / marker.name).exists())
        for rel in data:
            self.assertEqual((self.old / rel).read_bytes(), (self.new / rel).read_bytes())
        for rel in caches + unknown:
            self.assertFalse((self.new / rel).exists(), rel)
        with self.assertRaises(ValueError):
            self.migration.remove_verified(migration_id)
        self.migration.mark_verified(migration_id)
        receipt = self.migration.remove_verified(migration_id)
        self.assertEqual(receipt["count"], len(data), receipt["skipped"])
        for rel in caches + unknown:
            self.assertTrue((self.old / rel).is_file(), rel)
        self.assertEqual(self.migration.remove_verified(migration_id)["count"], 0)
        self.assertTrue(self.old.is_dir())

    def test_registered_plugins_and_project_revisions(self):
        store = PluginStore.for_data_root(self.old)
        for version, method in (("1.0.0", store.add), ("1.0.1", store.replace)):
            staging = self.base / "staging"
            manifest = json.dumps({"id": "demo.plugin", "version": version})
            write(staging / "plugin.json", manifest.encode())
            write(staging / "entry.py", b"raise AssertionError('must not execute')\n")
            method("demo.plugin", version, staging, enabled=True, origin="local_unsigned")
        for root in ("projects", "plugin-data/builtin.agent/projects"):
            ProjectStore(self.old / root).create("demo.plugin", name="演示")
        migration_id = self.relocate()
        self.assertEqual(self.migration.history()[0]["status"], "copied")
        for root in ("projects", "plugin-data/builtin.agent/projects"):
            self.assertTrue(ProjectStore(self.new / root).revisions("demo.plugin"))
        installed = PluginStore.for_data_root(self.new).list_installed()[0]
        self.assertEqual(installed.previous_good["version"], "1.0.0")
        self.assertEqual(installed.version, "1.0.1")
        self.assertEqual(self.relocate(), migration_id)

    def test_reject_overlap_links_unknown_targets_and_exhausted_space(self):
        write(self.old / "derived/source.npz", b"arrays")
        for path in [self.old, self.old / "inside", self.base, self.state / "child",
                     self.base / "_internal" / "profile", Path("relative")]:
            with self.subTest(target=path), self.assertRaises(ValueError):
                self.migration.prepare(self.old, path)
        with patch("bandscope.kernel.storage_migration.shutil.disk_usage",
                   return_value=SimpleNamespace(free=1)):
            with self.assertRaises(OSError):
                self.relocate()
        self.assertFalse(self.new.exists())
        user_file = write(self.new / "user.txt", b"my notes")
        with self.assertRaises(ValueError):
            self.relocate()
        self.assertEqual(user_file.read_bytes(), b"my notes")

    def test_registry_corruption_does_not_publish_invalid_copy(self):
        write(self.old / "plugins/registry.json", b'{"version":999,"plugins":{}}')
        with self.assertRaises(ValueError):
            self.relocate()
        self.assertFalse((self.new / "plugins").exists())
        self.assertTrue((self.old / "plugins/registry.json").exists())
        with self.assertRaises(ValueError):
            self.migration.mark_verified(self.migration.history()[0]["id"])

    def test_incomplete_copy_resumes_only_with_the_same_content(self):
        first = write(self.old / "derived/a.npz", b"first")
        write(self.old / "derived/b.npz", b"second")

        def cancel(message):
            if "2/2" in message:
                raise OSError("任务中断")

        with self.assertRaises(OSError):
            self.migration.migrate(self.old, self.new, cancel)
        record = self.migration.history()[0]
        self.assertEqual(record["status"], "copying")
        staged_file = self.new / (".bandscope-migrate-" + record["id"]) / "derived/a.npz"
        self.assertNotEqual(staged_file.stat().st_ino, first.stat().st_ino)
        before = staged_file.stat().st_ino
        after = StorageMigration(self.state).migrate(self.old, self.new)
        self.assertEqual(after["id"], record["id"])
        self.assertEqual((self.new / "derived/a.npz").stat().st_ino, before)
        self.assertEqual((self.new / "derived/b.npz").read_bytes(), b"second")

    def test_stage_tampering_and_late_source_change_prevent_switch(self):
        old = write(self.old / "derived/source.npz", b"original")

        def interrupt(message):
            if "校验暂存" in message:
                raise OSError("中断")

        with self.assertRaises(OSError):
            self.migration.migrate(self.old, self.new, interrupt)
        key = self.migration.history()[0]["id"]
        part = self.new / (".bandscope-migrate-" + key) / "derived/source.npz"
        part.write_bytes(b"modified")
        with self.assertRaises(ValueError):
            self.relocate()
        self.assertEqual(old.read_bytes(), b"original")

        def late_change(message):
            if "复核原目录" in message:
                write(self.old / "derived/new.npz", b"late")

        with self.assertRaises(ValueError):
            self.migration.migrate(self.old, self.base / "another", late_change)
        self.assertTrue((self.old / "derived/new.npz").exists())

    def test_retry_interrupted_publish(self):
        write(self.old / "settings/builtin.data.json", b"{}")
        write(self.old / "derived/source.npz", b"payload")
        rename = Path.rename
        def interrupt(path, target):
            if path.name == "settings":
                raise PermissionError("目录占用")
            return rename(path, target)
        with patch.object(Path, "rename", interrupt), self.assertRaises(PermissionError):
            self.relocate()
        self.assertTrue((self.new / "derived/source.npz").is_file())
        self.assertFalse((self.new / "settings").exists())
        record = self.migration.history()[0]
        self.assertEqual(self.relocate(), record["id"])
        self.assertTrue((self.new / "settings/builtin.data.json").is_file())

    def test_pending_file_is_resumed_only_if_it_is_ours(self):
        write(self.old / "derived/partial.npz", b"full content")

        def fail(source, stamp, output, progress):
            output.write(b"full")
            raise OSError("out of space")

        with patch("bandscope.kernel.storage_migration.checked_digest", fail), self.assertRaises(OSError):
            self.relocate()
        key = self.migration.history()[0]["id"]
        self.assertEqual(self.relocate(), key)
        self.assertEqual((self.new / "derived/partial.npz").read_bytes(), b"full content")
        another = self.base / "another"
        with patch("bandscope.kernel.storage_migration.checked_digest", fail), self.assertRaises(OSError):
            self.migration.migrate(self.old, another)
        key = self.migration.history()[0]["id"]
        incomplete = another / (".bandscope-migrate-" + key) / "derived/partial.npz"
        write(self.base / "unrelated", b"unrelated").replace(incomplete)
        with self.assertRaises(ValueError):
            self.migration.migrate(self.old, another)
        self.assertEqual(incomplete.read_bytes(), b"unrelated")

    def test_relocated_destination_requires_same_physical_directory_and_marker(self):
        mark(self.new, "b")
        write(self.old / "derived/a.npz", b"payload")
        key = self.relocate()
        impostor = self.base / "another"
        mark(impostor, "b")
        self.migration.relocate_target(impostor)
        self.assertEqual(self.migration.history()[0]["target"], str(self.new))
        moved = self.new.rename(self.base / "relocated")
        self.migration.relocate_target(moved)
        self.assertEqual(self.migration.history()[0]["target"], str(moved))
        self.migration.mark_verified(key)
        self.assertTrue(self.migration.compare(key)[0]["removable"])

    def test_orphan_history_is_read_only_and_can_only_be_copied_elsewhere(self):
        name = "agent/sessions/legacy.json"
        old_session = write(self.old / name, b"legacy")
        write(self.old / "unknown.txt", b"unmanaged")
        mark(self.old, "c")
        rows = {row["relative"]: row for row in self.migration.list_orphan(self.old)}
        self.assertFalse(any(row["removable"] for row in rows.values()))
        self.assertTrue(rows[name]["recoverable"])
        self.assertFalse(rows["unknown.txt"]["recoverable"])
        with self.assertRaises(ValueError):
            self.migration.recover_orphan(self.old, [name], self.old / "inside")
        copy = self.base / "manual-copy"
        self.assertEqual(self.migration.recover_orphan(self.old, [name], copy)["files"], [name])
        self.assertEqual(self.migration.recover_orphan(self.old, [name], copy)["count"], 0)
        self.assertEqual(old_session.read_bytes(), (copy / name).read_bytes())
        self.assertFalse(self.state.exists())

    def test_changed_copies_and_new_old_version_files_are_preserved(self):
        for letter in "abcde":
            write(self.old / f"derived/{letter}.npz", letter.encode())
        mark(self.old, "a")
        mark(self.new, "b")
        key = self.relocate()
        self.migration.mark_verified(key)
        write(self.new / "derived/a.npz", b"new calculation")
        write(self.old / "derived/b.npz", b"old version edit")
        write(self.old / "derived/new.npz", b"old version new")
        write(self.old / "custom.bin", b"mystery")
        (self.new / "derived/c.npz").unlink()
        swap = write(self.old / "replacement", b"d")
        swap.replace(self.old / "derived/d.npz")
        rows = {row["relative"]: row for row in self.migration.compare(key)}
        self.assertEqual(rows["derived/a.npz"]["status"], "changed")
        self.assertEqual(rows["derived/b.npz"]["status"], "changed")
        self.assertEqual(rows["derived/c.npz"]["status"], "old_only")
        self.assertFalse(rows["derived/d.npz"]["removable"])
        self.assertTrue(rows["derived/e.npz"]["removable"])
        self.assertTrue(rows["derived/new.npz"]["recoverable"])
        self.assertEqual(rows["custom.bin"]["status"], "unknown")
        result = self.migration.remove_verified(key)
        self.assertEqual(result["files"], ["derived/e.npz"], result)
        self.assertTrue((self.old / ".bandscope-root.json").exists())
        write(self.old / "derived/e.npz", b"again")
        self.assertEqual(self.migration.remove_verified(key)["count"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows 共享模式")
    def test_lock_on_either_copy_protects_source(self):
        original = write(self.old / "derived/locked.npz", b"data")
        key = self.relocate()
        self.migration.mark_verified(key)
        for path in (original, self.new / "derived/locked.npz"):
            with path.open("rb"):
                result = self.migration.remove_verified(key)
                self.assertEqual(result["count"], 0)
                self.assertTrue(result["skipped"])
                self.assertTrue(original.is_file())
        self.assertEqual(self.migration.remove_verified(key)["count"], 1)

    def test_recovery_is_raw_copy_and_never_overwrites_or_binds(self):
        session = "plugin-data/builtin.agent/sessions/test.json"
        write(self.old / session, b'{"task": "do not resume"}')
        key = self.relocate()
        self.migration.mark_verified(key)
        write(self.old / session, b"old copy")
        write(self.old / "derived/extra.npz", b"do not overwrite")
        external = self.base / "manual-copy"
        other = write(external / "derived/extra.npz", b"user copy")
        report = self.migration.recover(key, [session, "derived/extra.npz"], external)
        self.assertEqual(report["files"], [session])
        self.assertEqual(len(report["skipped"]), 1)
        self.assertEqual(other.read_bytes(), b"user copy")
        self.assertEqual((external / session).read_bytes(), b"old copy")
        self.assertEqual((self.old / session).read_bytes(), b"old copy")
        self.assertEqual((self.new / session).read_bytes(), b'{"task": "do not resume"}')
        for bad in ("../escape", "derived/../../escape.npz", "derived/a.npz:ads",
                    "derived/x\\..\\a.npz", "derived/CON.npz", ".bandscope-root.json"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.migration.recover(key, [bad], external)
        with self.assertRaises(ValueError):
            self.migration.recover(key, [session], self.new / "another")
        with self.assertRaises(ValueError):
            self.migration.compare("../not-a-record")

    def test_changed_directory_identity_is_not_accepted_even_with_same_marker(self):
        source = write(self.old / "derived/original.npz", b"science")
        mark(self.new, "a")
        key = self.relocate()
        self.migration.mark_verified(key)
        self.new.rename(self.base / "disconnected")
        mark(self.new, "a")
        with self.assertRaises(ValueError):
            self.migration.remove_verified(key)
        row = self.migration.compare(key)[0]
        self.assertFalse(row["removable"])
        self.assertTrue(row["recoverable"])
        self.assertEqual(source.read_bytes(), b"science")

    def test_links_not_followed_during_copy_or_history_cleanup(self):
        outside = self.base / "external"
        data = write(outside / "linked.npz", b"external file")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.old / "derived"))
        else:
            (self.old / "derived").symlink_to(outside, target_is_directory=True)
        key = self.relocate()
        self.migration.mark_verified(key)
        self.assertFalse((self.new / "derived").exists())
        self.assertFalse(self.migration.compare(key)[0]["recoverable"])
        report = self.migration.recover(key, ["derived/linked.npz"], self.base / "elsewhere")
        self.assertEqual(report["count"], 0)
        self.assertEqual(data.read_bytes(), b"external file")
