"""Validate stale writes when two stores share a project directory."""
import concurrent.futures
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from bandscope.kernel import projects


class ProjectLockTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = projects.ProjectStore(root)
        self.other = projects.ProjectStore(root)
        self.first.create("lab.project")
        self.path = ("lab.project", "README.md")
        self.old = self.first.file_digest(*self.path)

    def test_write_and_delete_must_wait_for_each_other(self):
        started = threading.Event()
        checked = threading.Event()
        release = threading.Event()
        atomic = projects._atomic_write

        def publish(path, data):
            if path.name == "README.md" and not started.is_set():
                started.set()
                self.assertTrue(release.wait(5))
            atomic(path, data)

        def remove():
            checked.set()
            return self.other.delete_file(*self.path, baseline_digest=self.old)

        with patch.object(projects, "_atomic_write", publish), concurrent.futures.ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.first.write_file, *self.path, b"pending", baseline_digest=self.old)
            try:
                self.assertTrue(started.wait(5))
                second = pool.submit(remove)
                self.assertTrue(checked.wait(5))
                with self.assertRaises(concurrent.futures.TimeoutError):
                    second.result(timeout=.05)
            finally:
                release.set()
            self.assertEqual(first.result().digest, self.first.file_digest(*self.path))
            with self.assertRaises(projects.ProjectError) as raised:
                second.result()
            self.assertEqual(raised.exception.code, "conflict")
        self.assertEqual(self.first.read_file(*self.path), b"pending")

    def test_reentrant_edit_cannot_supersede_a_newer_commit(self):
        def reenter(*args):
            self.other.write_file(*self.path, b"committed", baseline_digest=self.old)

        with self.assertRaises(projects.ProjectError) as raised:
            self.first.replace_file_with_baseline(*self.path, expected_baseline=self.old,
                                                  transform=lambda _: b"stale", before_commit=reenter)
        self.assertEqual(raised.exception.code, "conflict")
        self.assertEqual(self.first.read_file(*self.path), b"committed")
