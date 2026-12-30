"""Single-file commits must never overwrite a competing writer or infer success from a name."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from bandscope.exporting.file_commit import observe_commit, publish_file


class FileCommitTests(unittest.TestCase):
    def test_two_equal_names_only_one_commit_even_with_identical_input(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            barrier = threading.Barrier(2, timeout=10)
            with ThreadPoolExecutor(max_workers=2) as executor:
                for n in range(100):
                    path = root / f"扫描 {n}.csv"

                    def publish(index):
                        staged = root / f"{n}-{index}.tmp"
                        staged.write_bytes(b"same" if n % 2 else f"{index}".encode())
                        page = f"p{index}"
                        with observe_commit(page, "csv", path) as commit:
                            barrier.wait()
                            try:
                                publish_file(str(staged), str(path), page_id=page, format_id="csv",
                                             overwrite=False)
                            except FileExistsError:
                                self.assertTrue(staged.is_file())
                                self.assertFalse(commit.verified())
                                return None
                            self.assertTrue(commit.verified())
                            return index

                    winners = [w for w in executor.map(publish,[0,1]) if w is not None]
                    self.assertEqual(1,len(winners))
                    self.assertEqual(path.read_bytes(), b"same" if n%2 else str(winners[0]).encode())

    def test_no_confirmation_from_unrelated_or_changed_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "trace.csv"
            staged = Path(d) / "staged"
            with observe_commit("source", "csv", path) as outer:
                with observe_commit("other", "csv", path) as actual:
                    staged.write_bytes(b"new")
                    publish_file(str(staged),str(path),page_id="other",format_id="csv",overwrite=False)
                self.assertFalse(outer.verified())
                self.assertTrue(actual.verified())
                path.write_bytes(b"old")
                self.assertFalse(actual.verified())
                path.unlink()
                self.assertFalse(actual.verified())
