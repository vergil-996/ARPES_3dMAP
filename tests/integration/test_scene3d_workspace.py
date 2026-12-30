"""Source-free scenes remain independent through real workspace and export services."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication, QMenu

from bandscope.builtin.export.ui import _fill_export_menu
from bandscope.kernel.lifecycle import KernelRuntime


class SceneWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=self.root / "runtime", load_external_plugins=False)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.healthy, boot.to_dict())
        self.ws = self.kernel.services.lookup("core.workspace")
        self.persist = self.kernel.services.lookup("core.persistence")
        self.export = self.kernel.services.lookup("core.export")
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.agent.set_authorization_level("auto")
        self.session = self.agent.create_session(work_mode="analysis")
        receipt = self.agent.execute_tool("create_result", {
            "page_kind": "builtin:generic_scene3d", "title": "双塔",
            "request_id": "create-towers", "open_view": True, "activate": True,
            "params": {"scene": {"objects": [
                {"type": "cylinder", "radius": 1, "height": 3,
                 "repeat": {"count": 2, "offset": [4, 0, 0]}},
            ]}},
        }, session_id=self.session.id)
        self.assertTrue(receipt.get("ok") and receipt["view_opened"], receipt)
        self.pid = receipt["page_id"]
        self.app.processEvents()

    def test_independent_recipe_appends_without_acquiring_active_source(self):
        path = self.root / "scene.bsview.json"
        saved = self.persist.save_recipe(str(path), page_id=self.pid)
        self.assertTrue(saved.ok, saved)
        document = json.loads(path.read_text(encoding="utf8"))
        self.assertFalse(document["sources"])
        other = self.root / "unrelated.npz"
        np.savez(other, data=np.ones((4, 5, 6)))
        loaded = self.kernel.services.lookup("core.data").load_source(str(other), activate=True, auto_open=False)
        self.assertTrue(loaded.ok, loaded)
        home = self.ws.create_page("builtin:home", source_id=loaded.source_id, activate=True, open_view=True)
        self.assertTrue(home.ok, home)
        old = {p.page_id for p in self.ws.list_pages()}
        restored = self.persist.load_recipe(str(path))
        self.assertTrue(restored.ok, restored)
        new, = [p for p in self.ws.list_pages() if p.page_id not in old]
        self.assertIsNone(new.source_id)
        self.assertEqual(new.provenance["params"]["scene"], document["pages"][0]["payload"]["scene"])
        self.assertEqual(self.ws.get_page(home.page_id).source_id, loaded.source_id)

    def test_export_menu_and_preflight_use_the_geometry_not_a_volume(self):
        self.assertEqual(self.export.dialog_spec(self.pid)["data_formats"], ("json", "png"))
        menu = QMenu()
        self.addCleanup(menu.deleteLater)
        _fill_export_menu(menu, self.kernel.active_instance("builtin.export").context)
        self.assertEqual([a.text() for a in menu.actions()], ["导出为 JSON…", "导出为 PNG…"])
        for fmt in ("json", "png"):
            summary = self.export.pre_export_summary(self.pid, fmt)
            self.assertTrue(summary.get("ok"), summary)
            self.assertEqual(summary["content"], {"object_count": 1, "instance_count": 2})
            self.assertFalse(summary["shape"])
            self.assertFalse(self.export.pre_export_summary(self.pid, fmt, scope="source_raw")["ok"])
        path = self.root / "scene.json"
        receipt = self.export.export_page(self.pid, "json", str(path))
        self.assertTrue(receipt.ok, receipt)
        clone = self.ws.create_page("builtin:generic_scene3d", params=json.loads(path.read_text(encoding="utf8")))
        self.assertTrue(clone.ok, clone)
        self.assertIsNone(self.ws.get_page(clone.page_id).source_id)
