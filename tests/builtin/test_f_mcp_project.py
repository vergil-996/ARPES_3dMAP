"""Cross-check MCP project receipts against the editor, trial host and revision store."""
from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.mcp import Protocol
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.projects import compute_tree_digest, scaffold_extension_project


class McpProjectTests(unittest.TestCase):
    pid = "lab_f_project"

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        (root / "settings").mkdir()
        (root / "settings/builtin.data.json").write_text(
            json.dumps({"derived_root": str(root / "derived")}), encoding="utf-8"
        )
        self.kernel = KernelRuntime(data_root=root)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.rt.confirm_mcp_pair = Mock(return_value=True)
        self.projects = self.rt.projects
        source = scaffold_extension_project(root / "source", self.pid, template_kind="define_point")
        self.folder = self.projects.store.import_folder(source).path
        self.session = self.rt.active_session()
        self.session.work_mode = "authoring"
        self.session.project_id = self.pid
        self.ids = itertools.count(1)
        self._connect()

    def _connect(self):
        self.protocol = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        reply = self.protocol.receive({
            "jsonrpc": "2.0", "id": next(self.ids), "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "project-test", "version": "1"}},
        })
        self.assertIn("result", reply)
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.protocol.session.project_id, self.pid)

    def _send(self, name, **args):
        return self.protocol.receive({
            "jsonrpc": "2.0", "id": next(self.ids), "method": "tools/call",
            "params": {"name": name, "arguments": {"project_id": self.pid, **args}},
        })

    def _call(self, name, *, ok=True, **args):
        reply = self._send(name, **args)
        self.assertIn("result", reply)
        result = reply["result"]
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(result["isError"], not ok, data)
        self.assertEqual(data["ok"], ok, data)
        return data

    def _read(self, path):
        read = self._call("read_project_file", path=path)
        raw = (self.folder / path).read_bytes()
        self.assertTrue(read["complete"])
        self.assertEqual(read["content"].encode("utf-8"), raw)
        self.assertEqual(read["file_digest"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(read["project_digest"], compute_tree_digest(self.folder))
        return read

    def test_lost_write_reply_requires_reconciliation_after_reconnect(self):
        read = self._read("entry.py")
        revisions = self.projects.store.revisions
        before = len(revisions(self.pid))
        edit = dict(path="entry.py", content=read["content"] + "# 第一次修改\n",
                    baseline=read["file_digest"], request_id="first")
        written = self._call("write_project_file", **edit)
        self.assertEqual(self._call("write_project_file", **edit), written)
        conflict = self._call("write_project_file", ok=False, **dict(edit, content="# different"))
        self.assertEqual(conflict["error_code"], "request_conflict")
        self.assertFalse(conflict["executed"])
        self.assertEqual(len(revisions(self.pid)), before + 1)
        current = self._read("entry.py")
        self.assertEqual(current["project_digest"], written["project_digest"])
        self.assertEqual(current["content"], edit["content"])

        # Disconnect after real dispatch and history recording, before Protocol replies.
        grant = self.protocol.session
        dispatch = grant.call

        def disconnect(*args, **kwargs):
            data = dispatch(*args, **kwargs)
            grant.revoke()
            return data

        edit = dict(path="entry.py", content=current["content"] + "# 第二次修改\n",
                    baseline=current["file_digest"], request_id="lost")
        with patch.object(grant, "call", disconnect):
            lost = self._send("write_project_file", **edit)
        self.assertEqual(lost["error"]["code"], -32002)
        self.assertEqual(len(revisions(self.pid)), before + 2)
        self._connect()
        self.assertEqual(self.rt.confirm_mcp_pair.call_count, 2)
        self.assertNotEqual(grant.connection_id, self.protocol.session.connection_id)
        unknown = self._call("write_project_file", ok=False, **edit)
        self.assertEqual(unknown["error_code"], "write_unknown")
        self.assertFalse(unknown["retryable"])
        self.assertIsNot(unknown.get("executed"), False)
        recovered = self._read("entry.py")
        self.assertEqual(recovered["content"], edit["content"])
        self.assertEqual(len(revisions(self.pid)), before + 2)
        self.assertEqual(revisions(self.pid)[-1].digest, recovered["project_digest"])
        history = [e for e in self.session.entries if e.get("name") == "write_project_file"]
        self.assertEqual(len(history), 5)
        self.assertTrue(all(e["origin"] == "mcp" and e["client"] == "project-test" for e in history))
        self.assertEqual(history[-2]["result"]["project_digest"], recovered["project_digest"])
        self.assertEqual(history[-1]["result"]["error_code"], "write_unknown")

    def _verify_and_try(self, operation, digest):
        self.assertEqual(self._call("check_project")["digest"], digest)
        report = self._call("test_project")
        self.assertTrue(report["numeric_passed"] and report["interaction_passed"], report)
        self.assertEqual(report["content_sha256"], digest)
        trial = self._call(operation, confirmed_content_sha256=digest)
        self.assertEqual(trial["content_sha256"], digest)
        card = self.projects.card_summary(self.pid)
        self.assertEqual(card["test"], {"state": "passed", "content_sha256": digest})
        self.assertEqual(card["trial_digest"], digest)
        self.assertEqual(card["digest"], digest)

    def test_selftest_and_failed_reload_distinguish_current_source_from_live_trial(self):
        manifest = self._read("plugin.json")
        first = manifest["project_digest"]
        self._verify_and_try("load_project", first)
        updated = dict(json.loads(manifest["content"]), version="1.1.0")
        second = self._call("write_project_file", path="plugin.json", request_id="version",
                            content=json.dumps(updated), baseline=manifest["file_digest"])["project_digest"]
        self.assertNotEqual(first, second)
        stale = self.projects.card_summary(self.pid)
        self.assertEqual(stale["test"], {"state": "stale", "content_sha256": first})
        self.assertEqual(stale["trial_digest"], first)
        for digest, code in ((first, "content_changed"), (second, "selftest_required")):
            denied = self._call("reload_project", ok=False, confirmed_content_sha256=digest)
            self.assertEqual(denied["error_code"], code)
            self.assertEqual(denied["content_sha256"], second)
        self._verify_and_try("reload_project", second)

        entry = self._read("entry.py")
        broken = ("from bandscope.contracts.plugin import BandScopePlugin\n"
                  "class Plugin(BandScopePlugin):\n"
                  "    def activate(self, ctx):\n"
                  "        raise RuntimeError('failed trial')\n")
        third = self._call("write_project_file", path="entry.py", content=broken,
                           baseline=entry["file_digest"], request_id="break")["project_digest"]
        self.assertNotEqual(third, second)
        self.assertEqual(self._call("check_project")["digest"], third)
        self.rt.set_authorization_level("ask")
        self._connect()
        # Decline and then accept the trial, then approve the read and repair separately.
        self.rt.confirm_callback = Mock(side_effect=[False, True, True, True])
        refused = self._call("reload_project", ok=False, confirmed_content_sha256=third)
        self.assertEqual(refused["error_code"], "confirmation_required")
        failed = self._call("reload_project", ok=False, confirmed_content_sha256=third)
        self.assertEqual(self.rt.confirm_callback.call_count, 2)
        self.assertEqual(self.rt.confirm_callback.call_args.args[0]["content_sha256"], third)
        self.assertTrue(failed["status"]["active"])
        self.assertEqual(failed["status"]["version"], "1.1.0")
        self.assertEqual(failed["content_sha256"], second)
        self.assertEqual(self.kernel.active_instance(self.pid).version, "1.1.0")
        self.assertEqual(self.kernel.active_instance(self.pid).plugin.list_items(), ())
        card = self.projects.card_summary(self.pid)
        self.assertEqual(card["trial_digest"], second)
        self.assertEqual(card["test"], {"state": "stale", "content_sha256": second})
        self.assertEqual(card["digest"], third)
        draft = self._read("entry.py")
        self.assertEqual(draft["content"], broken)
        self.assertEqual(draft["project_digest"], third)
        repaired = self._call("write_project_file", path="entry.py", content=entry["content"],
                              baseline=draft["file_digest"], request_id="repair")
        self.assertEqual(repaired["project_digest"], second)
        self.assertEqual(compute_tree_digest(self.folder), second)
        prompts = [call.args[0] for call in self.rt.confirm_callback.call_args_list]
        self.assertEqual([p["tool"] for p in prompts[2:]], ["read_project_file", "write_project_file"])
