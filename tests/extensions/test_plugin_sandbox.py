"""Session-only source loading, trust and installation boundaries."""
import sys
import tempfile
import unittest
from pathlib import Path

from bandscope.extensions.api import PluginError, PluginRecord
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.upgrade import evaluate_upgrade
from tests.support.plugins import (
    DEFAULT_ENTRY_SOURCE, PLUGIN_ID, make_plugin_archive, make_source_plugin, manifest_payload,
    release_logging_entry, synthetic_source, write_v2_registry,
)


def modules():
    return {key for key in sys.modules if key.startswith("_bandscope_sandbox_")}


class SourceLoading(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.src = make_source_plugin(self.base / "source")
        self.manager = PluginManager(root=self.base / "installed")
        before = modules()
        self.addCleanup(lambda: self.assertEqual(modules(), before))
        self.addCleanup(self.manager.shutdown)

    def load(self):
        return self.manager.load_sandbox(self.src, confirm=lambda revision: True)

    def test_requires_exact_revision_before_import(self):
        marker = self.base / "imported"
        make_source_plugin(self.src, entry=f"open({str(marker)!r}, 'w').close()\n"+DEFAULT_ENTRY_SOURCE)
        def change(revision):
            (self.src / "helper.py").write_text("V=1", encoding="utf-8")
            return True
        for confirmation in (None, lambda revision: False, change):
            with self.assertRaises(PluginError):
                self.manager.load_sandbox(self.src, confirm=confirmation)
            self.assertFalse(marker.exists())
            self.assertFalse(self.manager.records)
        self.assertTrue(self.load().ready)
        self.assertTrue(marker.exists())

    def test_validation_and_import_cleanup(self):
        before = modules()
        for manifest, entry, reason in [
            ({}, "", "缺少字段"),
            (manifest_payload(api_version=900), "", "900"),
            (manifest_payload(capabilities=["nonsense"]), "", "nonsense"),
            (manifest_payload(entry_point=".bad:Plugin"), "", "入口"),
            (manifest_payload(), "Plugin = object()", "Plugin"),
            (manifest_payload(), "from . import child\nraise ValueError('boom')", "boom"),
        ]:
            with self.subTest(reason=reason):
                make_source_plugin(self.src, manifest=manifest, entry=entry)
                (self.src / "child.py").write_text("", encoding="utf-8")
                with self.assertRaisesRegex(PluginError, reason):
                    self.load()
                self.assertEqual(before, modules())
                self.assertFalse(self.manager.records)
        make_source_plugin(self.src)
        (self.src / "numpy").mkdir()
        with self.assertRaisesRegex(PluginError, "numpy"):
            self.load()
        self.assertFalse(self.manager.root.exists())

    def test_frozen_relative_imports_and_two_windows(self):
        make_source_plugin(self.src, entry=DEFAULT_ENTRY_SOURCE +
                           "    def value(self):\n        from .helper import v\n        return v\n")
        helper = self.src / "helper.py"
        helper.write_text("v=1", encoding="utf-8")
        one = self.load()
        helper.write_text("v=2", encoding="utf-8")
        other = PluginManager(root=self.manager.root)
        self.addCleanup(other.shutdown)
        two = other.load_sandbox(self.src, confirm=lambda _: True)
        self.assertNotEqual(type(one.instance).__module__, type(two.instance).__module__)
        self.assertEqual(one.instance.value(), 1)
        self.assertEqual(two.instance.value(), 2)
        self.assertEqual(one.path, "")
        self.assertEqual(one.origin, "sandbox")
        self.assertEqual(one.source_dir, str(self.src.resolve()))
        self.assertIsNone(self.manager.installed_manifest(one))
        self.manager.unload(PLUGIN_ID)
        self.assertIsNone(self.manager.record(PLUGIN_ID))
        self.assertEqual(two.instance.value(), 2)
        self.assertFalse((self.src / "__pycache__").exists())

    def test_install_conflicts_both_directions_and_no_registry_writes(self):
        m = self.manager
        path = write_v2_registry(m.root, {})
        baseline = path.read_bytes()
        archive = make_plugin_archive(self.base / "trial.bsplugin")
        m.records[PLUGIN_ID] = PluginRecord(PLUGIN_ID)
        with self.assertRaises(PluginError):
            self.load()
        m.records.clear()
        record = self.load()
        with self.assertRaises(PluginError):
            self.load()
        with self.assertRaisesRegex(PluginError, "开发"):
            m.install(archive, source=synthetic_source())
        self.assertIs(m.record(PLUGIN_ID), record)
        self.assertTrue(record.ready)
        self.assertFalse(evaluate_upgrade(m, None, target_version="2.0.0").items)
        for op in (m.retry_load, m.request_restore, m.note_removal, lambda key: m.set_enabled(key, False)):
            with self.assertRaises(PluginError):
                op(PLUGIN_ID)
        m.mark_healthy(PLUGIN_ID)
        m.report_init_failure(record, "broken panel")
        self.assertFalse(record.ready)
        m.unload(PLUGIN_ID)
        self.assertEqual(path.read_bytes(), baseline)

    def test_unreadable_registry_and_single_release(self):
        m = self.manager
        m.registry_error = "bad registry"
        log = self.base / "release.txt"
        make_source_plugin(self.src, entry=release_logging_entry(log))
        record = self.load()
        self.assertTrue(record.ready)
        m.mark_healthy(PLUGIN_ID)
        m.unload(PLUGIN_ID)
        self.load()
        m.shutdown()
        m.shutdown()
        self.assertEqual(log.read_text().splitlines(), ["release", "release"])
        self.assertFalse(m.root.exists())
