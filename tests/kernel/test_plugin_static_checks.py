# -*- coding: utf-8 -*-
"""Offline acceptance matrix P1-P5 for Phase 2B (plugin AST static checks & diagnostics)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bandscope.builtin.agent.projects import ProjectService
from bandscope.builtin.agent.auth import AuthorizationManager
from bandscope.kernel import projects as projects_module
from bandscope.kernel import selftest_runner


def _write_plugin(root: Path, plugin_id: str, entry_code: str, *, extra_files: dict = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": f"Test {plugin_id}",
        "version": "0.1.0",
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "synthetic test plugin",
        "author": "Test",
        "provides_services": [],
        "consumes_services": [],
        "contributes": {},
        "permissions": [],
        "selftest": {},
    }
    (root / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "entry.py").write_text(entry_code, encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


class PluginStaticChecksTests(unittest.TestCase):
    # P1: private_import blocks direct/alias/split imports, allows contracts/ui/relative/similar names
    def test_p1_private_import_rules_and_no_false_positives(self):
        with tempfile.TemporaryDirectory() as td:
            bad = _write_plugin(
                Path(td) / "ext.bad_imports",
                "ext.bad_imports",
                (
                    "import bandscope.app\n"
                    "import bandscope.builtin.agent as ag\n"
                    "from bandscope.kernel.projects import ProjectStore\n"
                    "from bandscope.rendering.render_core import Foo\n"
                    "from bandscope import builtin\n"
                    "from bandscope.rendering import render_core\n"
                    "import plugins.integral_demo\n"
                    "from plugins import edc_waterfall\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx): pass\n"
                ),
            )
            res = projects_module.check_project_directory(bad)
            self.assertFalse(res.ok)
            priv = [d for d in res.diagnostics if d["rule_id"] == "private_import"]
            self.assertEqual(len(priv), 8, priv)
            self.assertTrue(all(d["severity"] == "error" for d in priv))
            self.assertTrue(all(d["path"] == "entry.py" and d["line"] for d in priv))

            # import_folder must NOT misclassify private_import mentioning bandscope.builtin. as "reserved"
            store = projects_module.ProjectStore(Path(td) / "store")
            with self.assertRaises(projects_module.ProjectError) as cm:
                store.import_folder(bad)
            self.assertEqual(cm.exception.code, "invalid")

            # Valid plugin using contracts, shared ui, relative import, and similar names/strings/comments
            good = _write_plugin(
                Path(td) / "ext.good_imports",
                "ext.good_imports",
                (
                    "# import bandscope.builtin.agent\n"
                    "NOTE = 'from bandscope.kernel import projects'\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "from bandscope.ui import floating_layer\n"
                    "from . import helper\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx): pass\n"
                ),
                extra_files={"helper.py": "VALUE = 1\n"},
            )
            ok_res = projects_module.check_project_directory(good)
            self.assertTrue(ok_res.ok, ok_res.diagnostics)
            self.assertEqual(ok_res.diagnostics, ())

    # P2: blocking_activate warns on sync calls/aliases in activate(), skips nested/callbacks/unrelated .run()
    def test_p2_blocking_activate_warnings_and_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            warn_plug = _write_plugin(
                Path(td) / "ext.blocking",
                "ext.blocking",
                (
                    "import time as t\n"
                    "from subprocess import run as sp_run\n"
                    "from urllib.request import urlopen\n"
                    "from PyQt5.QtCore import QThread\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        t.sleep(0.1)\n"
                    "        sp_run(['echo', 'hi'])\n"
                    "        urlopen('http://example.invalid')\n"
                    "        QThread.msleep(10)\n"
                    "        def later():\n"
                    "            t.sleep(5)\n"
                    "        self.worker.run()\n"
                    "    def helper(self):\n"
                    "        t.sleep(1)\n"
                ),
            )
            res = projects_module.check_project_directory(warn_plug)
            self.assertTrue(res.ok)  # warning only!
            blk = [d for d in res.diagnostics if d["rule_id"] == "blocking_activate"]
            self.assertEqual(len(blk), 4, blk)
            self.assertEqual([d["line"] for d in blk], [8, 9, 10, 11])
            self.assertTrue(all(d["severity"] == "warning" for d in blk))

    # P3: unguarded_slot warns on unprotected raise/open/json.loads; skips handled/label-only; Chinese column accurate
    def test_p3_unguarded_slot_and_unicode_column(self):
        with tempfile.TemporaryDirectory() as td:
            plug = _write_plugin(
                Path(td) / "ext.slots",
                "ext.slots",
                (
                    "import json\n"
                    "from PyQt5.QtCore import pyqtSlot\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        self.btn.clicked.connect(self.on_connected)\n"
                    "    @pyqtSlot()\n"
                    "    def on_bad(self):\n"
                    "        前缀 = '中文'; json.loads('{}')\n"
                    "    def on_connected(self):\n"
                    "        try:\n"
                    "            raise ValueError('boom')\n"
                    "        finally:\n"
                    "            pass\n"
                    "    @pyqtSlot()\n"
                    "    def on_good(self):\n"
                    "        try:\n"
                    "            data = json.loads('{}')\n"
                    "        except ValueError:\n"
                    "            return None\n"
                    "        return data\n"
                    "    @pyqtSlot()\n"
                    "    def on_label_only(self):\n"
                    "        self.lbl.setText('ok')\n"
                    "    def plain_method(self):\n"
                    "        json.loads('{}')\n"
                ),
            )
            res = projects_module.check_project_directory(plug)
            self.assertTrue(res.ok)
            ug = [d for d in res.diagnostics if d["rule_id"] == "unguarded_slot"]
            self.assertEqual(len(ug), 2, ug)
            self.assertEqual([d["line"] for d in ug], [9, 12])
            # Verify 1-based Unicode character column for "        前缀 = '中文'; json.loads('{}')"
            line_text = "        前缀 = '中文'; json.loads('{}')"
            expected_col = line_text.index("json.loads") + 1
            self.assertEqual(ug[0]["column"], expected_col)
            # Never suggest bare except: pass
            self.assertTrue(all("except: pass" not in d["suggestion"] for d in ug))

    # P4: zero execution sentinel during check, import, selftest
    def test_p4_zero_execution_and_static_block(self):
        with tempfile.TemporaryDirectory() as td:
            sentinel = Path(td) / "executed.sentinel"
            bad = _write_plugin(
                Path(td) / "ext.sentinel",
                "ext.sentinel",
                (
                    f"open({str(sentinel)!r}, 'w').write('ran')\n"
                    "import bandscope.builtin.agent\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx): pass\n"
                ),
            )
            res = projects_module.check_project_directory(bad)
            self.assertFalse(res.ok)
            self.assertFalse(sentinel.exists())

            st_res = selftest_runner.run_selftest(bad, plugin_id="ext.sentinel")
            self.assertFalse(st_res.passed)
            self.assertFalse(sentinel.exists())

            store = projects_module.ProjectStore(Path(td) / "store")
            with self.assertRaises(projects_module.ProjectError):
                store.import_folder(bad)
            self.assertFalse(sentinel.exists())

    # P5: check -> ranged read -> local edit -> recheck fixes error with single revision; official plugins pass
    def test_p5_diagnose_edit_recheck_and_official_plugins(self):
        with tempfile.TemporaryDirectory() as td:
            svc = ProjectService(Path(td) / "agent", authorization=AuthorizationManager())
            pid = "ext.fixme"
            proj_dir = svc.store.root / pid
            _write_plugin(
                proj_dir,
                pid,
                (
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "from bandscope.builtin.agent import runtime\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        pass\n"
                ),
            )
            svc.store._snapshot(pid, proj_dir, summary="init", ok=True)
            c1 = svc.check(pid)
            self.assertFalse(c1["ok"])
            self.assertEqual(c1["diagnostics"][0]["rule_id"], "private_import")
            line = c1["diagnostics"][0]["line"]

            read1 = svc.read_file(pid, "entry.py", start_line=line, end_line=line)
            self.assertTrue(read1["ok"])
            edit1 = svc.edit_file(
                pid, "entry.py",
                edits=[{"old_text": read1["content"], "new_text": ""}],
                baseline=read1["baseline"],
                request_id="fix-1",
            )
            self.assertTrue(edit1["ok"], edit1)

            c2 = svc.check(pid)
            self.assertTrue(c2["ok"], c2)
            self.assertEqual(c2["diagnostics"], [])
            self.assertEqual(len(svc.store.revisions(pid)), 2)

        # Verify all 4 standalone official plugins have zero new blocking errors
        plugins_root = Path(__file__).resolve().parents[2] / "plugins"
        official = [p for p in sorted(plugins_root.iterdir()) if p.is_dir() and (p / "plugin.json").is_file()]
        self.assertEqual(len(official), 4)
        for p in official:
            res = projects_module.check_project_directory(p)
            self.assertTrue(res.ok, f"{p.name}: {res.diagnostics}")


if __name__ == "__main__":
    unittest.main()
