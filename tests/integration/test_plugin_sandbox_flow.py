"""Development plugin lifecycle with real cards, workers and an isolated window."""
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt5.QtWidgets import QApplication, QLabel

from bandscope.extensions.api import PluginError
from tests.support.plugins import make_source_plugin, manifest_payload
from tests.support.view_recipe import control_window, synthetic_npz


KEY = "trial"
ENTRY = """from bandscope.extensions.api import Plugin as Base
from PyQt5.QtWidgets import QLabel
from .version import TEXT

class Plugin(Base):
    released = 0

    def create_panel(self, host):
        self.host = host
        self.panel = QLabel(TEXT)
        return self.panel

    def on_context_changed(self, context):
        self.context = context

    def release(self):
        self.released += 1
"""


class SandboxFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = make_source_plugin(self.root / KEY, manifest=manifest_payload(KEY), entry=ENTRY)
        self.helper = self.source / "version.py"
        self.helper.write_text("TEXT='one'", encoding="utf-8")
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.session = self.window.plugin_session
        self.manager = self.session.manager
        self.accept = lambda revision: True

    def load(self, source=None):
        result = self.session.load_sandbox_plugin(source or self.source, confirm=self.accept)
        self.assertEqual(result.state, "completed", result.message)
        return self.manager.record(result.plugin_id).instance

    def copy_example(self, name):
        path = Path(__file__).resolve().parents[2] / "plugins" / name
        return shutil.copytree(path, self.root / name, ignore=shutil.ignore_patterns("__pycache__"))

    def wait(self, predicate):
        deadline = time.monotonic() + 7
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(predicate())

    def test_panel_reload_preflight_failure_and_retry(self):
        old = self.load()
        first = self.session.instance_token(KEY)
        self.assertEqual(old.panel.text(), "one")
        self.assertIs(old.context, self.session.current_context())
        self.assertIn(KEY, self.window.page_render._extension_cards)
        self.helper.write_text("TEXT='two'", encoding="utf-8")
        with self.assertRaises(PluginError):
            self.session.reload_plugin(KEY, confirm=lambda _: False)
        make_source_plugin(self.source, manifest=manifest_payload("other"), entry=ENTRY)
        with self.assertRaises(PluginError):
            self.session.reload_plugin(KEY, confirm=self.accept)
        self.assertEqual(self.session.instance_token(KEY), first)
        self.assertEqual(old.released, 0)
        make_source_plugin(self.source, manifest=manifest_payload(KEY, version="2.0.0"), entry=ENTRY)
        change = self.session.reload_plugin(KEY, confirm=self.accept)
        self.assertEqual(change.state, "completed", change.message)
        new = self.manager.record(KEY).instance
        self.assertEqual(self.manager.record(KEY).version, "2.0.0")
        self.assertEqual(new.panel.text(), "two")
        self.assertEqual(old.released, 1)
        self.assertNotIn(type(old).__module__, sys.modules)
        self.assertEqual(self.session.card_ids(), [KEY])
        self.assertIsNot(old.host, new.host)
        self.assertNotEqual(first, self.session.instance_token(KEY))
        for broken in ["raise RuntimeError('import failed')",
                       ENTRY.replace("return self.panel", "raise RuntimeError('panel failed')")]:
            (self.source / "entry.py").write_text(broken, encoding="utf-8")
            result = self.session.reload_plugin(KEY, confirm=self.accept)
            self.assertEqual(result.state, "failed")
            self.assertIn("failed", result.message)
            self.assertFalse(self.manager.record(KEY).ready)
            self.assertNotIn(KEY, self.manager._sandbox_modules)
            self.assertNotIn(KEY, self.window.page_render._extension_cards)
        (self.source / "entry.py").write_text(ENTRY, encoding="utf-8")
        self.assertEqual(self.session.reload_plugin(KEY, confirm=self.accept).state, "completed")
        last = self.manager.record(KEY).instance
        self.assertEqual(self.session.unload_plugin(KEY).state, "completed")
        self.assertNotIn(KEY, self.window.page_render._extension_cards)
        self.assertNotIn(KEY, self.session.errors())
        self.assertEqual(new.released, 1)
        self.assertEqual(last.released, 1)

    def test_failed_activation_waits_for_its_worker_before_release(self):
        started, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        original = self.session._mount_record

        def work(snapshot, params, cancel):
            started.set()
            gate.wait(5)

        def mount_then_fail(record, *args, **kwargs):
            original(record, *args, **kwargs)
            self.session._analysis_runner.submit(
                KEY, SimpleNamespace(page_id="p", snapshot_id="s"), work,
                owner=self.session.instance_token(KEY))
            self.assertTrue(started.wait(3))
            return "activation failed"

        with patch.object(self.session, "_mount_record", side_effect=mount_then_fail):
            result = self.session.load_sandbox_plugin(self.source, confirm=self.accept)
        self.assertEqual(result.state, "failed")
        old = self.manager.record(KEY).instance
        self.assertEqual(old.released, 0)
        self.assertIn(type(old).__module__, sys.modules)
        gate.set()
        self.wait(lambda: self.manager.record(KEY).instance is None)
        self.assertEqual(old.released, 1)
        self.assertNotIn(type(old).__module__, sys.modules)
        self.assertIn("activation failed", self.manager.record(KEY).load_error)
        self.assertEqual(self.session.reload_plugin(KEY, confirm=self.accept).state, "completed")

    def start_blocking_work(self):
        started, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def work(snapshot, params, cancel):
            started.set()
            gate.wait(5)

        runner = self.session._analysis_runner
        runner.submit(KEY, SimpleNamespace(page_id="p", snapshot_id="s"), work,
                      owner=self.session.instance_token(KEY))
        self.assertTrue(started.wait(3))
        return gate

    def test_source_changed_while_waiting_is_not_imported(self):
        old = self.load()
        gate = self.start_blocking_work()
        result = self.session.reload_plugin(KEY, confirm=self.accept, timeout_ms=5000)
        self.assertEqual(result.state, "pending")
        marker = self.root / "unapproved"
        self.helper.write_text(f"open({str(marker)!r}, 'w').close()\nTEXT='other'", encoding="utf-8")
        gate.set()
        self.wait(lambda: result.state != "pending")
        self.assertEqual(result.state, "failed", result.message)
        self.assertIn("重新确认", result.message)
        self.assertFalse(marker.exists())
        self.assertEqual(old.released, 1)
        self.assertNotIn(type(old).__module__, sys.modules)
        self.assertFalse(self.manager.record(KEY).ready)
        self.assertEqual(self.session.reload_plugin(KEY, confirm=self.accept).state, "completed")
        self.assertTrue(marker.exists())

    def test_timeout_keeps_modules_until_worker_exits(self):
        old = self.load()
        gate = self.start_blocking_work()
        progress = self.session.unload_plugin(KEY, timeout_ms=0)
        self.assertEqual(progress.state, "pending")
        self.session.poll_replacements()
        self.assertEqual(progress.state, "timeout")
        self.assertEqual(self.session.instance_token(KEY), "")
        self.assertIn(type(old).__module__, sys.modules)
        self.assertEqual(old.released, 0)
        with self.assertRaises(PluginError):
            self.session.reload_plugin(KEY, confirm=self.accept)
        gate.set()
        self.wait(lambda: self.manager.record(KEY) is None)
        self.assertEqual(old.released, 1)
        self.assertNotIn(type(old).__module__, sys.modules)

    def test_read_only_registry_ui_and_real_swarm_settings(self):
        self.manager.registry_error = "broken"
        directory = self.copy_example("voxel_swarm_intro")
        panel = self.window.open_plugin_manager()
        tab = panel.sandbox_tab
        panel.tabs.setCurrentWidget(tab)
        tab.confirm = self.accept
        panel._report = Mock()
        with patch("bandscope.extensions.sandbox_panel.QFileDialog.getExistingDirectory",
                   return_value=str(directory)):
            tab.load_button.click()
        self.assertEqual(tab.table.rowCount(), 1, panel._report.call_args)
        key = "voxel_swarm_intro"
        self.assertEqual(tab.selected().plugin_id, key)
        self.assertIsNone(panel._installed_record(key))
        self.assertEqual(panel.table.rowCount(), 0)
        self.assertTrue(tab.settings_button.isEnabled())
        tab.settings_button.click()
        dialog = panel._settings_dialogs[key]
        old = tab.selected().instance
        path = directory / "settings_panel.py"
        path.write_text(path.read_text(encoding="utf-8").replace('QLabel("体素蜂群入场"', 'QLabel("新版蜂群"'),
                        encoding="utf-8")
        tab.reload_button.click()
        self.assertNotIn(key, panel._settings_dialogs)
        self.assertFalse(dialog.isVisible())
        self.assertIsNot(old, tab.selected().instance)
        tab.settings_button.click()
        self.assertIn("新版蜂群", [l.text() for l in panel._settings_dialogs[key].findChildren(QLabel)])
        tab.unload_button.click()
        self.assertEqual(tab.table.rowCount(), 0)
        self.assertNotIn(key, panel._settings_dialogs)
        self.assertFalse(panel._report.called, panel._report.call_args)

    def test_existing_numerical_page_survives_derived_reload_and_unload(self):
        path = self.root / "sample.npz"
        synthetic_npz(path)
        w = self.window
        self.assertTrue(w.load_data(str(path)))
        w.core.source_identity.future.result(timeout=15)
        w.on_canvas_axis_slice("xz")
        ws = w.left_workspace
        source = ws.current_page_id
        integral = self.load(self.copy_example("integral_demo"))
        integral._panel.on_run()
        self.wait(lambda: any(p.page_kind == "plugin_curve" for p in ws.page_specs.values()))
        curve = next(p for p in ws.page_specs.values() if p.page_kind == "plugin_curve")
        key = "edc_waterfall"
        self.load(self.copy_example(key))
        self.assertTrue(any(a[0] == key+":create" for a in self.session.integration_actions()))
        pid = w._on_page_create_requested(source, key+":create")
        self.assertTrue(pid)
        spec = ws.page_by_id(pid)
        ws.activate_page(source)
        self.assertEqual(self.session.reload_plugin(key, confirm=self.accept).state, "completed")
        self.assertNotIn(pid, self.session._derived._cache)
        self.assertEqual(self.session.derived_render_context(spec)["view"], "waterfall")
        self.assertIs(self.manager.record("integral_demo").instance, integral)
        self.session.unload_plugin(key)
        self.assertFalse(any(a[0] == key+":create" for a in self.session.integration_actions()))
        self.session.unload_plugin("integral_demo")
        self.assertIs(ws.page_by_id(curve.page_id), curve)
