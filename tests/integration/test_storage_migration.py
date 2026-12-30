"""Location selection, relocation and history through the real kernel services."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bandscope.kernel import storage_startup
from bandscope.kernel.storage_admin import StorageAdmin
from bandscope.kernel.storage_location import Locations
from bandscope.kernel.storage_migration import StorageMigration
from bandscope.kernel.storage_paths import StoragePaths


def save(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


_SECOND_WINDOW = """
from pathlib import Path
import sys
from bandscope.kernel.storage_location import Locations

install, old, state, ready = map(Path, sys.argv[1:])
other = Locations(install, legacy=old, state=state)
try:
    with other.exclusive():
        other.enter()
    ready.touch()
    sys.stdin.readline()
finally:
    other.close()
"""


class StorageLocationFlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.legacy = self.base / "volume-1" / "BandScope"
        self.account_state = self.base / "volume-1" / "BandScopeStorage"
        self.program = self.base / "volume-2" / "BandScope"
        self.program.mkdir(parents=True)
        self.target = self.program / "UserData"
        self.cache = self.program / "Cache"
        self.account = self._start()

    def _start(self):
        if hasattr(self, "account"):
            self.account.close()
        account = Locations(self.program, legacy=self.legacy, state=self.account_state)
        self.addCleanup(account.close)
        with account.exclusive():
            account.enter()
        self.account = account
        return account

    def _older_install(self):
        self.package = save(self.legacy / "updates/BandScope-2.0.5-Windows-x64-NVIDIA-Setup.exe", b"exe")
        save(self.legacy / "kernel/boot_sentinel.json", b"{}")
        self.assertEqual(self.account.candidates(), [])
        self.derived = save(self.legacy / "derived/example.npz", b"synthetic payload")
        self.preferences = save(self.legacy / "settings/builtin.shell.json", b'{"theme":"dark"}')
        self.assertEqual(self.account.candidates(), [self.legacy])
        with self.account.exclusive():
            self.account.select("data", self.legacy, reuse=True, later=True)
            self.account.select("cache", self.cache)
        self.assertFalse((self.legacy / ".bandscope-root.json").exists())
        installed = StorageAdmin(self.account.paths())
        self.assertTrue(installed.locations()["later"])
        return installed

    def _apply(self, progress=None):
        with self.account.exclusive():
            self.account.apply_pending(progress)
        return StorageAdmin(self.account.paths())

    def test_mixed_legacy_installation_across_simulated_volumes_and_old_copy_cleanup(self):
        first = self._older_install()
        summary = first.prepare("data", self.target)
        self.assertEqual(summary["cache_bytes"], self.package.stat().st_size)
        self.assertFalse(self.target.exists())
        first.schedule("data", self.target)
        self.assertEqual(self.account.check_active(), self.legacy)
        self.assertFalse(self.target.exists())

        def on_one_volume(operation):
            def run(a, b, *args, **kwargs):
                left, right = (Path(p).relative_to(self.base).parts[0] for p in (a, b))
                if left != right:
                    raise OSError(errno.EXDEV, "cross-device link")
                return operation(a, b, *args, **kwargs)
            return run

        self._start()
        with patch("os.replace", on_one_volume(os.replace)), patch("os.rename", on_one_volume(os.rename)):
            admin = self._apply()
        self.assertEqual(self.account.check_active(), self.target)
        self.assertEqual(self.account.check_active("cache"), self.cache)
        self.assertFalse(admin.locations()["later"])
        self.assertFalse((self.target / "updates").exists())
        self.assertEqual(self.package.read_bytes(), b"exe")
        self.assertEqual((self.target / "derived/example.npz").read_bytes(), self.derived.read_bytes())
        self.assertTrue(admin.locations()["verifying"])
        migration_id = next(row["id"] for row in admin.history() if row["status"] == "copied")
        with self.assertRaises(ValueError):
            admin.remove_verified(migration_id)
        # Relaunch after switching but before the first healthy boot.
        self._start()
        admin = StorageAdmin(self.account.paths())
        self.assertTrue(admin.locations()["verifying"])
        self.assertEqual(self.account.confirm()["id"], migration_id)
        self.assertIsNone(self.account.confirm())
        self.assertTrue(self.derived.exists())
        self.preferences.write_bytes(b'{"theme":"light"}')
        late = save(self.legacy / "derived/later.npz", b"late")
        statuses = {item["relative"]: item for item in admin.compare(migration_id)}
        self.assertEqual(statuses["derived/later.npz"]["status"], "old_only")
        self.assertFalse(statuses["settings/builtin.shell.json"]["removable"])
        manual = self.base / "manual"
        self.assertEqual(admin.recover(migration_id, ["derived/later.npz"], manual)["count"], 1)
        self.assertEqual((manual / "derived/later.npz").read_bytes(), b"late")
        for bad in (self.target, self.cache, self.program, self.legacy):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                admin.recover(migration_id, ["derived/later.npz"], bad)
        result = admin.remove_verified(migration_id)
        self.assertIn("derived/example.npz", result["files"], result)
        self.assertFalse(self.derived.exists())
        self.assertTrue(self.package.exists())
        self.assertTrue(self.preferences.exists())
        self.assertTrue(late.exists())
        self.assertEqual(admin.remove_verified(migration_id)["count"], 0)

    def test_interruption_preserves_pending_binding_and_reuses_verified_content(self):
        self._older_install().schedule("data", self.target)
        self._start()

        def stop(message):
            if "2/" in message:
                raise InterruptedError("power loss")

        with self.assertRaises(InterruptedError):
            self._apply(stop)
        self.assertEqual(self.account.check_active(), self.legacy)
        self.assertTrue(self.derived.exists())
        first_id = StorageMigration(self.account_state).history()[0]["id"]
        self._start()
        self.assertTrue(StorageAdmin(self.account.paths()).locations()["pending"])
        self._apply()
        self.assertEqual(self.account.confirm()["id"], first_id)
        self.assertEqual(self.account.check_active(), self.target)
        self.assertEqual(self.account.check_active("cache"), self.cache)

    def test_other_process_holds_lease_until_exit(self):
        self._older_install().schedule("data", self.target)
        self._start()
        ready = self.base / "ready"
        with subprocess.Popen(
            [sys.executable, "-c", _SECOND_WINDOW, str(self.program), str(self.legacy),
             str(self.account_state), str(ready)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as child:
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.025)
                self.assertTrue(ready.exists(), "第二个进程未能取得运行锁")
                with self.assertRaises(ValueError):
                    self._apply()
                self.assertFalse(self.target.exists())
                self.assertEqual(self.account.check_active(), self.legacy)
            finally:
                try:
                    _, errors = child.communicate(b"\n", timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
            self.assertEqual(child.returncode, 0, errors)
        self._apply()
        self.assertEqual(self.account.check_active(), self.target)
        self.assertTrue(self.account.confirm())

    def test_missing_data_disk_never_falls_back_and_relocation_rebinds_history(self):
        elsewhere = self.base / "disk-E" / "profile"
        self._older_install().schedule("data", elsewhere)
        self._start()
        self._apply()
        old_paths = self.account.paths()
        self.assertIsInstance(old_paths, StoragePaths)
        moved = elsewhere.rename(self.base / "disk-F")
        with self.assertRaises(OSError):
            old_paths.path("derived")
        self._start()
        with self.assertRaises(OSError):
            self.account.verify("data")
        with self.assertRaises(OSError):
            self.account.confirm()
        self.assertFalse(elsewhere.exists())
        self.assertFalse(self.target.exists())
        self.assertTrue(self.derived.exists())
        with self.account.exclusive():
            self.account.relocate(moved)
        key = self.account.confirm()["id"]
        self.assertEqual(Path(self.account.paths().path("derived")), moved / "derived")
        admin = StorageAdmin(self.account.paths())
        self.assertEqual(admin.compare(key)[0]["status"], "identical")
        self.assertGreater(admin.remove_verified(key)["count"], 0)
        self.assertTrue((moved / "derived/example.npz").exists())

    def test_missing_cache_does_not_move_data_or_prevent_explicit_reselection(self):
        admin = self._older_install()
        self.cache.rename(self.base / "offline-cache")
        with self.assertRaises(OSError):
            self.account.paths().path("tmp")
        self.assertFalse(self.cache.exists())
        self.assertEqual(Path(self.account.paths().path("derived")), self.legacy / "derived")
        alternate = self.base / "different-cache"
        admin.schedule("cache", alternate)
        self._start()
        self._apply()
        self.assertEqual(self.account.check_active(), self.legacy)
        self.assertEqual(self.account.check_active("cache"), alternate)
        self.assertFalse(self.cache.exists())
        self.assertTrue(self.package.exists())
        self.assertFalse(self.target.exists())

    def test_original_drive_can_be_disconnected_after_copy_until_cleanup(self):
        self._older_install().schedule("data", self.target)
        self._start()
        admin = self._apply()
        offline = self.legacy.rename(self.base / "offline")
        key = self.account.confirm()["id"]
        with self.assertRaises((OSError, ValueError)):
            admin.remove_verified(key)
        self.assertTrue((offline / "derived/example.npz").is_file())
        offline.rename(self.legacy)
        self.assertGreater(admin.remove_verified(key)["count"], 0)

    def test_explicit_new_profile_keeps_reconnected_drive_read_only(self):
        self._older_install()
        offline = self.legacy.rename(self.base / "offline")
        self._start()
        with self.account.exclusive():
            self.account.select("data", self.target)
        admin = StorageAdmin(self.account.paths())
        offline.rename(self.legacy)
        key = next(row["id"] for row in admin.history() if row["status"] == "orphan")
        rows = admin.compare(key)
        self.assertFalse(any(row["removable"] for row in rows))
        self.assertTrue(any(row["recoverable"] for row in rows))
        with self.assertRaises(ValueError):
            admin.remove_verified(key)
        report = admin.recover(key, ["derived/example.npz"], self.base / "manual")
        self.assertEqual(report["count"], 1)
        self.assertTrue(self.derived.exists())
        self.assertFalse((self.target / "derived").exists())

    def test_interrupted_boot_exit_then_retry_keeps_the_current_target(self):
        self._older_install().schedule("data", self.target)
        self._start()
        self._apply()
        with self.account.exclusive(), patch.object(storage_startup, "_choice") as prompt:
            self.assertTrue(storage_startup._resume_verification(self.account))
            prompt.assert_not_called()
        for answer in ("exit", "retry"):
            self._start()
            with self.account.exclusive(), patch.object(storage_startup, "_choice", return_value=answer):
                self.assertEqual(storage_startup._resume_verification(self.account), answer == "retry")
            self.assertEqual(self.account.check_active(), self.target)
            self.assertTrue(self.derived.exists())
        self.assertEqual(self.account.confirm()["status"], "verified")
        self._start()
        with self.account.exclusive(), patch.object(storage_startup, "_choice") as prompt:
            self.assertTrue(storage_startup._resume_verification(self.account))
            prompt.assert_not_called()

    def test_recovery_reviews_both_directions_and_preserves_both_trees(self):
        self._older_install().schedule("data", self.target)
        self._start()
        self._apply()
        with self.account.exclusive():
            self.assertFalse(self.account.begin_verification())
        new = save(self.target / "derived/new.npz", b"new result")
        old = save(self.legacy / "derived/old.npz", b"old result")
        settings = save(self.target / "settings/builtin.shell.json", b'{"theme":"light"}')
        self._start()
        with self.account.exclusive():
            review = self.account.review_previous()
            self.assertEqual(review["only_new"], ["derived/new.npz"])
            self.assertEqual(review["only_old"], ["derived/old.npz"])
            self.assertEqual(review["changed"], ["settings/builtin.shell.json"])
            new.write_bytes(b"revised")
            with self.assertRaises(ValueError):
                self.account.restore_previous(review)
            self.assertEqual(self.account.check_active(), self.target)
            with (
                patch.object(storage_startup, "_choice", side_effect=["review", "review"]),
                patch.object(storage_startup, "_run_progress", side_effect=lambda _, action: action(None)),
                patch.object(storage_startup, "_confirm_previous", side_effect=[False, True]) as confirm,
            ):
                self.assertTrue(storage_startup._resume_verification(self.account))
                self.assertEqual(confirm.call_count, 2)
        self._start()
        self.assertEqual(self.account.check_active(), self.legacy)
        self.assertEqual(self.account.check_active("cache"), self.cache)
        self.assertIsNone(self.account.confirm())
        self.assertEqual(new.read_bytes(), b"revised")
        self.assertEqual(old.read_bytes(), b"old result")
        self.assertEqual(settings.read_bytes(), b'{"theme":"light"}')
        self.assertEqual(self.preferences.read_bytes(), b'{"theme":"dark"}')
        self.assertFalse((self.legacy / "derived/new.npz").exists())
        self.assertFalse((self.target / "derived/old.npz").exists())
        admin = StorageAdmin(self.account.paths())
        restored = next(row for row in admin.history() if Path(row["source"]) == self.target)
        self.assertFalse(any(row["removable"] for row in admin.compare(restored["id"])))
        with self.assertRaises(ValueError):
            admin.remove_verified(restored["id"])

    def test_recovery_refuses_a_replaced_old_root(self):
        self._older_install().schedule("data", self.target)
        self._start()
        self._apply()
        with self.account.exclusive():
            self.account.begin_verification()
        self._start()
        self.legacy.rename(self.base / "detached")
        replacement = save(self.legacy / "derived/example.npz", b"unrelated")
        with self.account.exclusive(), self.assertRaises(ValueError):
            self.account.review_previous()
        self.assertEqual(self.account.check_active(), self.target)
        self.assertEqual(replacement.read_bytes(), b"unrelated")

    def test_preview_without_a_usable_target_does_not_create_directories(self):
        data = save(self.legacy / "derived/item.npz", b"payload")
        summary = StorageMigration.inspect_source(self.legacy)
        self.assertEqual(summary["bytes"], data.stat().st_size)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.account_state / "migrations").exists())
