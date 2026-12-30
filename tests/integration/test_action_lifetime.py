"""Authorization must outlive neither an explicit narrowing nor a source grant."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.mcp import Protocol
from bandscope.contracts.agent import AgentToolContribution
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_COMPUTE, CORE_SHELL, CORE_WORKSPACE, EXT_AGENT_TOOLS, EXT_SPECTRAL_ANALYSES,
)
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import require_manifest_payload
from tests.support.view_recipe import synthetic_npz


OLD_ID = "lab_lifetime"
ACTION = "lab_lifetime:read"
ANALYSIS = "lab_values:mean"
SPECTRAL = "builtin.spectral_analysis."
LOCAL = "lab_reader:local"
SHARED = "lab_reader:shared"
REPORT = "lab_summary:report"

_ENTRY = """
from bandscope.contracts.agent import AgentToolContribution
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, EXT_AGENT_TOOLS

class Plugin(BandScopePlugin):
    def activate(self, ctx):
        shell = ctx.get_service(CORE_SHELL)
        action = ctx.plugin_id + ":read"
        ctx.track(shell.register_command(action, "Read", lambda: {"ok": True, "version": ctx.version}))
        ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
            tool_id=action, title="Read", description_plain="Read version", command_id=action,
        ))
"""


class _Lab(BandScopePlugin):
    def activate(self, ctx):
        self.shell = ctx.get_service(CORE_SHELL)
        self.workspace = ctx.get_service(CORE_WORKSPACE)

        def mean(request):
            snap = request.snapshot
            return {"x": snap.axes[2].values, "y": snap.array.mean(axis=(0, 1))}

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES, ANALYSIS, mean, entry="mean", accepts=">=1,<2",
            metadata={"required_data_kinds": ["3d"], "result_kind": "curve"},
        )


class _Reader(BandScopePlugin):
    def activate(self, ctx):
        self.calls = []
        access = ctx.get_service("kernel.action_access")
        for action in (LOCAL, SHARED):
            def read(args, key=action):
                self.calls.append((key, access.channel()))
                return {"ok": True, "value": 3}

            ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
                tool_id=action, title=action, description_plain="Read one scalar", handler=read,
            ))


class _Summary(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        self.cache = self.readers()
        ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
            tool_id=REPORT, title="Report", description_plain="Summarize a reading", handler=self.report,
            parameters_schema={"type": "object", "properties": {
                "reader": {"type": "string"}, "cached": {"type": "boolean"}},
                "required": ["reader", "cached"]},
        ))

    def readers(self):
        return {entry.tool_id: entry for entry in self.ctx.contributions(EXT_AGENT_TOOLS)
                if entry.tool_id in (LOCAL, SHARED)}

    def report(self, args):
        entries = self.cache if args["cached"] else self.readers()
        self.last_visible = set(entries)
        reader = entries.get(args["reader"])
        if reader is None:
            return {"ok": False, "error_code": "unavailable"}
        return reader.handler({})


class ActionLifetimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(self.app.processEvents)
        self._boot()

    def _boot(self):
        self.kernel = KernelRuntime(data_root=self.root / "data", load_external_plugins=False)
        self.addCleanup(self.kernel.shutdown)
        result = self.kernel.boot()
        self.assertTrue(result.ok and result.healthy, result.to_dict())
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.agent.set_authorization_level("auto")
        self.session = self.agent.active_session()
        manifest = require_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": "lab_values", "name": "Values",
            "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "extensions": {"contributes": [{
                "point": EXT_SPECTRAL_ANALYSES, "accepts": ">=1,<2", "version": "1.0",
                "id": ANALYSIS, "entry": "mean",
            }]},
            "action_access": {"version": 1, "actions": {ANALYSIS: "internal"}},
        })
        self.lab = _Lab()
        self.kernel.activate_plugin_object(self.lab, plugin_id=manifest.id, version=manifest.version,
                                           manifest=manifest, origin=PluginOrigin.LOCAL_UNSIGNED)

    def _load_version(self, version, *, marked=False):
        directory = self.root / version
        directory.mkdir()
        payload = {
            "manifest_version": 2, "api_version": "2.0", "id": OLD_ID, "name": OLD_ID,
            "version": version, "entry_point": "entry:Plugin", "contributes": {"agent_tools": [ACTION]},
            "requires_app": ">=2.3.0,<3.0.0" if marked else ">=2.0.0,<3.0.0",
        }
        if marked:
            payload["action_access"] = {"version": 1, "actions": {ACTION: "manual"}}
        (directory / "entry.py").write_text(_ENTRY, encoding="utf-8")
        (directory / "plugin.json").write_text(json.dumps(payload), encoding="utf-8")
        manifest = require_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
        if self.kernel.active_instance(OLD_ID):
            reload = self.kernel.reload_plugin(OLD_ID, manifest=manifest, directory=directory)
            self.assertTrue(reload.ok, reload.message)
        else:
            self.kernel.activate_manifest(manifest, directory, origin=PluginOrigin.LOCAL_UNSIGNED)
        manual = self.lab.shell.execute_command(ACTION)
        self.assertTrue(manual.ok, manual)
        self.assertEqual(manual.result["version"], version)

    def test_explicit_narrowing_prevents_later_unmarked_versions_restoring_legacy_access(self):
        self._load_version("1.0.0")
        self.assertIn(ACTION, self.agent.mcp_tools())
        self.assertTrue(self.agent.execute_tool(ACTION, {})["ok"])
        for version in ("1.1.0", "1.2.0", "1.3.0"):
            with self.subTest(version=version):
                if version == "1.3.0":
                    self.kernel.shutdown()
                    self._boot()
                self._load_version(version, marked=version == "1.1.0")
                self.assertNotIn(ACTION, self.agent.catalog())
                self.assertNotIn(ACTION, self.agent.mcp_tools())
                self.assertEqual(self.agent.execute_tool(ACTION, {})["error_code"], "not_authorized")

    def _load_classic(self, plugin, pid, actions, shared):
        manifest = require_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": pid, "name": pid,
            "version": "1.0.0", "entry_point": "entry:Plugin", "requires_app": ">=2.3.0,<3.0.0",
            "contributes": {"agent_tools": actions},
            "action_access": {"version": 1, "actions": {shared: "external"}},
        })
        self.kernel.activate_plugin_object(plugin, plugin_id=pid, version=manifest.version,
                                           manifest=manifest, origin=PluginOrigin.LOCAL_UNSIGNED)

    def test_classic_handlers_recheck_current_caller_for_live_and_manually_cached_contributions(self):
        reader, summary = _Reader(), _Summary()
        self._load_classic(reader, "lab_reader", [LOCAL, SHARED], SHARED)
        self._load_classic(summary, "lab_summary", [REPORT], REPORT)
        self.assertEqual(set(summary.cache), {LOCAL, SHARED})
        self.agent.confirm_mcp_pair = lambda prompt: True
        protocol = Protocol(self.agent._approve_mcp_client, self.agent._report_mcp_tool)
        init = protocol.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "clientInfo": {"name": "test", "version": "1"},
            "capabilities": {},
        }})
        self.assertIn("result", init)
        protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        next_id = iter(range(2, 100))

        def report(channel, action, cached):
            args = {"reader": action, "cached": cached}
            if channel == "manual":
                return summary.report(args)
            if channel == "internal":
                return self.agent.execute_tool(REPORT, args, session_id=self.session.id)
            reply = protocol.receive({"jsonrpc": "2.0", "id": next(next_id), "method": "tools/call",
                                      "params": {"name": REPORT, "arguments": args}})
            self.assertIn("result", reply)
            return json.loads(reply["result"]["content"][0]["text"])

        for cached in (False, True):
            self.assertEqual(report("manual", LOCAL, cached)["value"], 3)
            for channel in ("internal", "external"):
                with self.subTest(cached=cached, channel=channel):
                    before = list(reader.calls)
                    self.assertFalse(report(channel, LOCAL, cached)["ok"])
                    if not cached:
                        self.assertEqual(summary.last_visible, {SHARED})
                    self.assertEqual(reader.calls, before)
                    self.assertEqual(report(channel, SHARED, cached)["value"], 3)
                    self.assertEqual(reader.calls, [*before, (SHARED, channel)])

        ui = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        ui.restrict("lab_reader", SHARED, "manual")
        for cached in (False, True):
            for channel in ("internal", "external"):
                with self.subTest(revoked=True, cached=cached, channel=channel):
                    before = list(reader.calls)
                    self.assertFalse(report(channel, SHARED, cached)["ok"])
                    if not cached:
                        self.assertEqual(summary.last_visible, set())
                    self.assertEqual(reader.calls, before)
            self.assertEqual(report("manual", SHARED, cached)["value"], 3)

        ui.restrict("lab_reader", SHARED, "external")
        replacement = _Reader()
        switched = self.kernel.reload_plugin("lab_reader", plugin=replacement)
        self.assertTrue(switched.ok, switched.message)
        previous_calls = list(reader.calls)
        self.assertFalse(report("external", SHARED, True)["ok"])
        self.assertEqual(reader.calls, previous_calls)
        self.assertEqual(replacement.calls, [])
        self.assertEqual(report("external", SHARED, False)["value"], 3)
        self.assertEqual(replacement.calls, [(SHARED, "external")])

    def _submit(self):
        path = self.root / "data.npz"
        synthetic_npz(path, seed=7)
        source = self.lab.shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(source.ok and source.result.ok, source)
        self.sid = source.result.source_id
        page = self.lab.workspace.create_page("builtin:home", source_id=self.sid, params={"frame_index": 0},
                                              open_view=False, activate=False)
        self.assertTrue(page.ok, page)
        self.pid = page.page_id
        self.agent.toggle_source(self.session.id, self.sid, True)
        started = self.agent.execute_tool(SPECTRAL + "run_external_analysis", {
            "analysis_id": ANALYSIS, "page_id": self.pid, "params": {}, "activate": False, "open_view": False,
        }, session_id=self.session.id)
        self.assertTrue(started["ok"], started)
        self.task = started["result"]["task_id"]
        # Hold Qt delivery until the worker and completion callback have returned.
        compute = self.kernel.services.lookup(CORE_COMPUTE)
        try:
            self.assertTrue(compute.wait_for_owner_exit("lab_values", timeout=3))
        finally:
            compute.resume_owner("lab_values")

    def _lookup(self, action="get_analysis_task"):
        return self.agent.execute_tool(SPECTRAL + action, {"task_id": self.task}, session_id=self.session.id)

    def _assert_no_identifiers(self, action, *identifiers):
        reply = self._lookup(action)
        self.assertFalse(reply["ok"], reply)
        serialized = json.dumps(reply, ensure_ascii=False)
        for value in (self.sid, self.pid, *identifiers):
            self.assertNotIn(value, serialized)

    def test_withdrawn_source_hides_completed_receipt_from_status_and_cancel(self):
        self._submit()
        self.app.processEvents()
        finished = self._lookup()
        self.assertTrue(finished["ok"], finished)
        self.assertEqual(finished["result"]["state"], "succeeded")
        result_id = finished["result"]["page_id"]
        self.assertEqual(self.lab.workspace.get_page(result_id).parent_page_id, self.pid)
        self.agent.toggle_source(self.session.id, self.sid, False)
        for action in ("get_analysis_task", "cancel_analysis_task"):
            with self.subTest(action=action):
                self._assert_no_identifiers(action, result_id)
        self.assertIsNotNone(self.lab.workspace.get_page(result_id))

    def test_revoking_before_delivery_blocks_running_and_late_receipts(self):
        self._submit()
        self.agent.toggle_source(self.session.id, self.sid, False)
        self._assert_no_identifiers("get_analysis_task")
        self.app.processEvents()
        self._assert_no_identifiers("get_analysis_task")
        self.assertEqual({p.page_id for p in self.lab.workspace.list_pages()}, {self.pid})
