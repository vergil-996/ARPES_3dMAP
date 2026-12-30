"""Filesystem checks for the storage page; all content is synthetic."""
import os
from pathlib import Path
import tempfile
import unittest

from bandscope.kernel.storage_cleanup import Cleanup, LEGACY, LOGS, TEMP
from bandscope.kernel.storage_paths import StoragePaths


class CleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.cache = self.root / "cache"
        self.paths = StoragePaths(self.data, self.cache)
        self.addCleanup(self.paths.close)
        self.admin = Cleanup(self.paths)
        self.folder = self.data / "updates"
        self.folder.mkdir(parents=True)
        self.packages = [self.folder / f"BandScope-2.0.{i}-Windows-x64-NVIDIA-Setup.exe" for i in (3, 4, 5)]
        for i, path in enumerate(self.packages):
            path.write_bytes(b"x" * (i + 1))

    def test_preview_is_opt_in_single_use_and_path_free(self):
        snapshot = self.admin.scan()
        self.assertEqual(snapshot["groups"][LEGACY], 6)
        self.assertEqual(len(snapshot["items"]), 3)
        self.assertFalse(any(x["selected"] for x in snapshot["items"]))
        row = next(x for x in snapshot["items"] if x["size"] == 1)
        result = self.admin.execute(snapshot["preview"], [row["id"], row["id"]])
        self.assertEqual(result, {"count": 1, "bytes": 1, "skipped": []})
        self.assertFalse(self.packages[0].exists())
        self.assertEqual(self.packages[1].read_bytes(), b"xx")
        self.assertEqual(self.packages[2].read_bytes(), b"xxx")
        with self.assertRaises(ValueError):
            self.admin.execute(snapshot["preview"], [row["id"]])
        with self.assertRaises(ValueError):
            self.admin.execute(self.admin.scan()["preview"], [str(self.packages[1])])

    def test_replaced_file_cancelled_scan_and_unknown_content(self):
        unknown = self.folder / "other.part"
        unknown.write_bytes(b"keep")
        for relative in ("derived/old.npz", "plugins/plugins-index.json",
                         "plugin-data/builtin.agent/sessions/123.json",
                         "projects/old/a.py", "settings/user.json", "other/previous-output/old.blend"):
            path = self.data / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"keep")
        with self.assertRaises(InterruptedError):
            self.admin.scan(lambda: True)
        snapshot = self.admin.scan()
        self.assertEqual(len(snapshot["items"]), 3)
        row = snapshot["items"][0]
        path = Path(row["path"])
        os.replace(unknown, path)
        result = self.admin.execute(snapshot["preview"], [row["id"]])
        self.assertEqual(result["count"], 0)
        self.assertTrue(result["skipped"])
        self.assertEqual(path.read_bytes(), b"keep")

    def test_live_lease_released_and_unknown_temp_are_distinct(self):
        folder = Path(self.paths.allocate_temp("mat"))
        (folder / "source.npz").write_bytes(b"abc")
        other = folder.with_name("bandscope-mat-" + "0" * 32)
        other.mkdir()
        (other / "keep.npz").write_bytes(b"keep")
        self.assertNotIn(TEMP, [r["group"] for r in self.admin.scan()["items"]])
        self.paths.release_temp(str(folder))
        snapshot = self.admin.scan()
        row, = [r for r in snapshot["items"] if r["group"] == TEMP]
        self.assertTrue(row["selected"])
        self.assertEqual(self.admin.execute(snapshot["preview"], [row["id"]])["bytes"], 3)
        self.assertFalse(folder.exists())
        self.assertTrue((other / "keep.npz").exists())

    def test_modified_temp_and_hard_link_not_deleted(self):
        folder = Path(self.paths.allocate_temp("oneshot"))
        (folder / "work").mkdir()
        (folder / "work/result.npz").write_bytes(b"data")
        self.paths.release_temp(str(folder))
        outside = self.root / "protected"
        os.link(self.packages[0], outside)
        snapshot = self.admin.scan()
        self.assertNotIn(str(self.packages[0]), [r["path"] for r in snapshot["items"]])
        row, = [r for r in snapshot["items"] if r["group"] == TEMP]
        (folder / "extra").touch()
        result = self.admin.execute(snapshot["preview"], [row["id"]])
        self.assertEqual(result["count"], 0)
        self.assertTrue((folder / "work/result.npz").exists())
        self.assertEqual(outside.read_bytes(), b"x")
        self.assertNotIn(TEMP, [r["group"] for r in self.admin.scan()["items"]])

    def test_busy_log_and_unrelated_files_are_retained(self):
        folder = self.cache / "logs"
        folder.mkdir(parents=True)
        path = folder / "blender-export-20260101-010101-abcdef01.log"
        path.write_text("ok")
        (folder / "user.log").write_text("keep")
        snapshot = self.admin.scan()
        row, = [r for r in snapshot["items"] if r["group"] == LOGS]
        self.assertFalse(row["selected"])
        if os.name == "nt":
            with path.open("ab"):
                result = self.admin.execute(snapshot["preview"], [row["id"]])
            self.assertTrue(result["skipped"])
            self.assertTrue(path.exists())
        self.assertTrue((folder / "user.log").exists())
