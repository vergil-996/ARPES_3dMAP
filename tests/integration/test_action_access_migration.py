"""2A: old action identities and effective scopes at the real kernel/shell boundary."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import numpy as np

from bandscope.builtin.agent.mcp import Protocol
from bandscope.contracts.agent import AuthorizationClass
from bandscope.contracts.errors import ErrorCode, NotAuthorizedError
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE, EXT_AGENT_TOOLS
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import load_manifest_dir
from bandscope.kernel.packaging import build_package, extract_archive
from tests.plugins._official_support import ensure_app, prepare_data_root, process_events, write_synthetic_4d


# Frozen from BandScope 2.2.2 before adding action_access. Neither the candidate
# manifests nor a developer's checkout/history determine the expected IDs.
_OLD_PACKAGES = {
    "edc_waterfall": ("2.0.2", {"edc_waterfall:create": {}}),
    "flat_band_opacity": ("2.0.0", {
        "flat_band_opacity:set_state": {"state": {"enabled": True, "background": 0.5, "bands": []}},
        "flat_band_opacity:clear": {},
    }),
    "integral_demo": ("2.0.0", {"integral_demo:analyze": {"axis": "y"}, "integral_demo:cancel": {}}),
    "voxel_swarm_intro": ("2.0.0", {
        "voxel_swarm_intro:set_params": {"params": {"points": 12000, "magnet": 3.0}},
        "voxel_swarm_intro:clear_overlays": {},
    }),
}
_OLD_PROPERTIES = {
    "integral_demo:analyze": {"axis": {"type": "string", "enum": ["x", "y"]}},
    "flat_band_opacity:set_state": {"state": {"type": "object"}},
    "voxel_swarm_intro:set_params": {"params": {"type": "object"}},
}
_CHANNELS = {"manual": (), "internal": ("internal",), "external": ("internal", "external")}

# Synthetic packages run the old registration path. Echo arguments, origin and
# call count so a denied command cannot silently execute behind a failed receipt.
_ENTRY = """
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, EXT_AGENT_TOOLS


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        shell = ctx.get_service(CORE_SHELL)
        access = ctx.get_service("kernel.action_access", required=False)

        def handler_for(key):
            calls = 0
            def handle(**kwargs):
                nonlocal calls
                calls += 1
                return {"ok": True, "action": key, "args": kwargs, "calls": calls,
                        "channel": access.channel() if access else "manual"}
            return handle

        for key, title in COMMANDS.items():
            ctx.track(shell.register_command(key, title, handler_for(key)))
            if key in TOOLS:
                ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
                    tool_id=key, title=title, description_plain=title, command_id=key,
                    op_class=AuthorizationClass.PROJECT_EDIT,
                    parameters_schema={"type": "object", "properties": PROPERTIES.get(key, {}),
                                       "required": []},
                ))
"""


class _Consumer(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx


class ActionAccessMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_root = prepare_data_root(self.root)
        self.addCleanup(process_events, self.app)
        self.addCleanup(lambda: self.kernel.shutdown())
        self._boot()

    def _boot(self):
        self.kernel = KernelRuntime(data_root=self.data_root, external_plugin_roots=[])
        receipt = self.kernel.boot()
        self.assertTrue(receipt.ok and receipt.healthy, receipt.to_dict())
        consumer = _Consumer()
        self.kernel.activate_plugin_object(consumer, plugin_id="migration_observer", version="1.0.0",
                                           origin=PluginOrigin.LOCAL_UNSIGNED)
        self.ctx = consumer.ctx
        self.shell = self.ctx.get_service(CORE_SHELL)
        # Provider contexts supply the privileged invocation and local UI scopes.
        # The command caller and contribution reader remain the ordinary plugin.
        agent_instance = self.kernel.active_instance("builtin.agent")
        self.rt = agent_instance.plugin.runtime
        self.agent = agent_instance.context.get_service("kernel.action_access")
        self.ui = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")

    def _package(self, pid, version, keys, *, scopes=None, titles=None, declared=None, local_only=()):
        project = self.root / "source" / version / pid
        project.mkdir(parents=True)
        manifest = {
            "manifest_version": 2, "api_version": "2.0", "id": pid, "name": pid,
            "version": version, "requires_app": ">=2.0.0,<3.0.0", "entry_point": "entry:Plugin",
            "contributes": {"agent_tools": list(keys if declared is None else declared)},
        }
        if scopes is not None:
            manifest["requires_app"] = ">=2.3.0,<3.0.0"
            manifest["action_access"] = {"version": 1, "actions": scopes}
        commands = {key: (titles or {}).get(key, key) for key in (*keys, *local_only)}
        code = f"COMMANDS = {commands!r}\nTOOLS = {tuple(keys)!r}\nPROPERTIES = {_OLD_PROPERTIES!r}\n"
        (project / "entry.py").write_text(code + _ENTRY, encoding="utf-8")
        (project / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        return self._unpack(project, version, old=scopes is None)

    def _unpack(self, project, version, *, old):
        path = self.root / "packages" / version / (project.name + ".bsplugin")
        # The current packager marks unversioned new projects as manual. Build
        # the historical fixture with the pre-declaration host's compatibility.
        package = build_package(project, path, app_version="2.2.2") if old else build_package(project, path)
        directory = self.root / "unpacked" / version / project.name
        verified = extract_archive(package.path, directory)
        compatibility = load_manifest_dir(directory, app_version="2.2.2")
        self.assertEqual(compatibility.ok, old, compatibility.message)
        return verified.manifest, directory

    def _load(self, package):
        manifest, directory = package
        pid = manifest.id
        if self.kernel.active_instance(pid):
            result = self.kernel.reload_plugin(pid, manifest=manifest, directory=directory)
            self.assertTrue(result.ok, result.message)
        else:
            instance = self.kernel.activate_manifest(manifest, directory, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertTrue(instance.active)
        return {item.tool_id: item for item in self.ctx.contributions(EXT_AGENT_TOOLS)
                if item.tool_id.startswith(pid + ":")}

    def _check_scope(self, item, scope, *, legacy, args=None):
        key = item.tool_id
        pid = key.split(":")[0]
        row = self.ui.describe(pid)[key]
        self.assertEqual((row["scope"], row["legacy"]), (scope, legacy))
        arguments = args or {}
        previous = None
        for channel in ("manual", "internal", "external", "manual"):
            allowed = channel == "manual" or channel in _CHANNELS[scope]
            if channel != "manual":
                self.assertEqual(self.agent.allows(item, channel), allowed, (key, channel))
            origin = self.agent.invocation(channel) if channel != "manual" else nullcontext()
            with origin:
                receipt = self.shell.execute_command(key, **arguments)
            self.assertEqual(receipt.ok, allowed, (key, channel, receipt.message))
            if not allowed:
                self.assertEqual(receipt.code, ErrorCode.NOT_AUTHORIZED.value)
                continue
            payload = receipt.result
            self.assertEqual((payload["action"], payload["args"], payload["channel"]), (key, arguments, channel))
            if previous is not None:
                self.assertEqual(payload["calls"], previous + 1)
            previous = payload["calls"]

    def _connect_legacy_client(self):
        self.rt.active_session()
        self.rt.set_authorization_level("ask")
        self.prompts = []

        def approve(prompt):
            self.prompts.append(prompt)
            return True

        self.rt.confirm_callback = approve
        self.rt.confirm_mcp_pair = lambda prompt: True
        self.protocol = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        reply = self.protocol.receive({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "migration", "version": "1"}},
        })
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.request_number = 1

    def _invoke(self, channel, wrapped, key, args):
        self.request_number += 1
        name = "run_plugin_action" if wrapped else key
        payload = ({"tool_id": key, "params": args, "request_id": f"old-{self.request_number}"}
                   if wrapped else args)
        if channel == "internal":
            return self.rt.execute_tool(name, payload)
        reply = self.protocol.receive({
            "jsonrpc": "2.0", "id": self.request_number, "method": "tools/call",
            "params": {"name": name, "arguments": payload},
        })
        if "error" in reply:
            self.assertEqual(reply["error"], {"code": -32602, "message": "Unknown tool"}, reply)
            return {"ok": False, "error_code": "unknown_tool"}
        return json.loads(reply["result"]["content"][0]["text"])

    def _slice(self):
        path = write_synthetic_4d(self.root / "old-actions.npz")
        loaded = self.shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(loaded.ok and loaded.result.ok, loaded)
        sid = loaded.result.source_id
        ws = self.ctx.get_service(CORE_WORKSPACE)
        home = ws.create_page("builtin:home", source_id=sid, params={"frame_index": 0},
                              open_view=False, activate=False)
        self.assertTrue(home.ok, home)
        page = ws.create_page("builtin:axis_integral", source_id=sid, parent_page_id=home.page_id,
                              params={"source_page_id": home.page_id, "axis_index": 0},
                              open_view=True, activate=True)
        self.assertTrue(page.ok, page)
        self.rt.toggle_source(self.rt.active_session().id, sid, True)
        return ws, page

    def test_legacy_ids_and_arguments_through_paired_client_before_and_after_upgrade(self):
        ws, target = self._slice()
        self._connect_legacy_client()
        canvas = self.ctx.get_service(CORE_CANVAS)
        plane = canvas.capture_view_snapshot(target.view_id)
        self.assertEqual(plane.array.ndim, 2)
        expected_y = np.sum(plane.array, axis=0, dtype=np.float64)
        for pid, (version, actions) in _OLD_PACKAGES.items():
            for old in (True, False):
                if old:
                    self._load(self._package(pid, version, actions))
                else:
                    source = Path(__file__).resolve().parents[2] / "plugins" / pid
                    self._load(self._unpack(source, "candidate", old=False))
                listed = self.protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                names = {t["name"] for t in listed["result"]["tools"]}
                for key, args in actions.items():
                    self.assertIn(key, names)
                    self.assertIn(key, self.rt.catalog())
                    count = 0
                    for channel in ("internal", "external"):
                        for wrapped in (False, True):
                            with self.subTest(key=key, old=old, channel=channel, wrapped=wrapped):
                                self.assertTrue(ws.activate_view(target.view_id).ok)
                                before = {p.page_id for p in ws.list_pages()}
                                asked = len(self.prompts)
                                response = self._invoke(channel, wrapped, key, args)
                                self.assertTrue(response["ok"], response)
                                self.assertEqual(response["command_id"], key)
                                self.assertEqual(len(self.prompts), asked + 1)
                                result = response["result"]
                                self.assertTrue(result["ok"], result)
                                if old:
                                    count += 1
                                    self.assertEqual((result["channel"], result["args"], result["calls"]),
                                                     (channel, args, count))
                                elif key == "integral_demo:analyze":
                                    deadline = time.monotonic() + 5
                                    while time.monotonic() < deadline and len(ws.list_pages()) == len(before):
                                        process_events(self.app, rounds=1)
                                        time.sleep(0.01)
                                added = [p for p in ws.list_pages() if p.page_id not in before]
                                if old or key not in ("edc_waterfall:create", "integral_demo:analyze"):
                                    self.assertEqual(added, [])
                                    continue
                                self.assertEqual(len(added), 1)
                                page = added[0]
                                self.assertEqual(page.source_id, target.source_id)
                                if key == "edc_waterfall:create":
                                    self.assertEqual(page.page_kind, "edc_waterfall:waterfall")
                                    self.assertEqual(page.page_id, result["page_id"])
                                    self.assertEqual(page.parent_page_id, target.page_id)
                                    self.assertTrue(ws.close_view(result["view_id"]).ok)
                                else:
                                    self.assertEqual(page.page_kind, "builtin:generic_curve")
                                    curve = page.provenance["params"]["base_curve"]
                                    np.testing.assert_allclose(curve["y_data"], expected_y, rtol=1e-6)

    def test_seven_legacy_commands_and_current_official_replacements(self):
        for pid, (version, actions) in _OLD_PACKAGES.items():
            with self.subTest(plugin=pid):
                old = self._load(self._package(pid, version, actions))
                self.assertEqual(set(old), set(actions))
                for key, args in actions.items():
                    self._check_scope(old[key], "external", legacy=True, args=args)
                # These are the shipped sources under test, never the installed plugins.
                source = Path(__file__).resolve().parents[2] / "plugins" / pid
                current = self._load(self._unpack(source, "candidate", old=False))
                for key, args in actions.items():
                    item = current[key]
                    self.assertEqual(item.command_id, key)
                    self.assertEqual(item.op_class, AuthorizationClass.PROJECT_EDIT)
                    self.assertFalse(item.parameters_schema.get("required"))
                    for name, schema in _OLD_PROPERTIES.get(key, {}).items():
                        actual = item.parameters_schema["properties"][name]
                        for field, value in schema.items():
                            self.assertEqual(actual[field], value)
                    self.assertFalse(self.ui.describe(pid)[key]["legacy"])
                    for channel in ("internal", "external"):
                        self.assertFalse(self.agent.allows(old[key], channel))
                        self.assertTrue(self.agent.allows(item, channel))
                        with self.agent.invocation(channel):
                            receipt = self.shell.execute_command(key, **args)
                        # The shell accepted and forwarded the original arguments. Missing
                        # 2D input is an expected business refusal for analyze/create.
                        self.assertTrue(receipt.ok, receipt.message)
                        missing_input = {
                            "integral_demo:analyze": ErrorCode.INPUT_UNAVAILABLE.value,
                            "edc_waterfall:create": ErrorCode.NO_SOURCE_PAGE.value,
                        }
                        if key in missing_input:
                            self.assertFalse(receipt.result["ok"])
                            self.assertEqual(receipt.result["code"], missing_input[key])
                        else:
                            self.assertTrue(receipt.result["ok"], receipt.result)

    def test_first_registration_is_frozen_across_renames_new_ids_and_explicit_narrowing(self):
        pid = "integral_demo"
        analyze, cancel = "integral_demo:analyze", "integral_demo:cancel"
        batch, renamed = "integral_demo:batch", "integral_demo:renamed"
        original = self._load(self._package(pid, "2.0.0", [analyze, cancel], titles={analyze: "积分"}))
        self._connect_legacy_client()
        self._check_live_routes({analyze: "external", cancel: "external"})
        mixed = self._load(self._package(pid, "2.0.1", [analyze, cancel, batch, renamed],
                                         titles={analyze: "单图积分", renamed: "积分"}))
        self.assertFalse(self.agent.allows(original[analyze], "external"))
        self.assertEqual(self.ui.describe(pid)[analyze]["title"], "单图积分")
        for key in (analyze, cancel):
            self._check_scope(mixed[key], "external", legacy=True)
        for key in (batch, renamed):
            self._check_scope(mixed[key], "manual", legacy=False)
        self._check_live_routes({analyze: "external", cancel: "external", batch: "manual", renamed: "manual"})
        new = self._load(self._package(pid, "2.0.2", mixed,
                                       scopes={analyze: "internal", cancel: "manual", renamed: "external"}))
        for key, scope in ((analyze, "internal"), (cancel, "manual"), (batch, "manual"), (renamed, "external")):
            self._check_scope(new[key], scope, legacy=False)
        self._check_live_routes({analyze: "internal", cancel: "manual", batch: "manual", renamed: "external"})
        with self.assertRaises(NotAuthorizedError):
            self.ui.restrict(pid, analyze, "external")

    def _check_live_routes(self, scopes):
        # Keep the same MCP grant across replacements. A manual call on either
        # side of the attempts detects hidden writes even on a rejected route.
        for key, scope in scopes.items():
            before = self.shell.execute_command(key).result["calls"]
            successes = 0
            for channel in ("internal", "external"):
                for wrapped in (False, True):
                    with self.subTest(action=key, scope=scope, channel=channel, wrapped=wrapped):
                        should_run = channel in _CHANNELS[scope]
                        response = self._invoke(channel, wrapped, key, {})
                        self.assertEqual(response["ok"], should_run, response)
                        if should_run:
                            self.assertEqual(response["result"]["channel"], channel)
                            successes += 1
                        else:
                            expected = "unknown_tool" if channel == "external" and not wrapped else "not_authorized"
                            self.assertEqual(response["error_code"], expected, response)
            after = self.shell.execute_command(key).result["calls"]
            self.assertEqual(after - before, successes + 1)

    def test_legacy_requires_both_manifest_and_registration(self):
        pid = "review"
        live, absent, omitted, local = ("review:" + s for s in ("live", "absent", "omitted", "local"))
        first = self._load(self._package(pid, "1.0.0", [live, omitted], declared=[live, absent],
                                         local_only=[local]))
        self.assertNotIn(absent, first)
        self._check_scope(first[omitted], "manual", legacy=False)
        self.assertTrue(self.shell.execute_command(local).ok)
        with self.agent.invocation("internal"):
            self.assertEqual(self.shell.execute_command(local).code, ErrorCode.NOT_AUTHORIZED.value)
        second = self._load(self._package(pid, "1.0.1", [live, absent, omitted, local]))
        self._check_scope(second[live], "external", legacy=True)
        for key in (absent, omitted, local):
            self._check_scope(second[key], "manual", legacy=False)

    def test_existing_host_record_is_not_widened_by_a_legacy_manifest(self):
        # The old plugin format alone could not express internal-only access.
        # Simulate a host which already knows the individual historical limits.
        self.kernel.shutdown()
        scopes = {"review:manual": "manual", "review:inside": "internal", "review:both": "external"}
        record = self.data_root / "kernel" / "action-access.json"
        record.parent.mkdir(exist_ok=True)
        record.write_text(json.dumps({"limits": {}, "legacy": {"review": scopes}}), encoding="utf-8")
        self._boot()
        actions = self._load(self._package("review", "1.0.0", scopes))
        for key, scope in scopes.items():
            self._check_scope(actions[key], scope, legacy=True)
        self._connect_legacy_client()
        self._check_live_routes(scopes)

    def test_new_package_defaults_to_manual_even_if_an_unmarked_version_returns(self):
        pid, key = "new_review", "new_review:preview"
        new = self._load(self._package(pid, "1.0.0", [key], scopes={}))
        self._check_scope(new[key], "manual", legacy=False)
        # An unmarked package cannot bootstrap a legacy grant after a marked
        # package has already established this plugin's identity.
        unmarked = self._load(self._package(pid, "1.0.1", [key]))
        self._check_scope(unmarked[key], "manual", legacy=False)

    def test_current_packager_does_not_recreate_legacy_rights_for_same_unmarked_source(self):
        pid, key = "review", "review:measure"
        old = self._load(self._package(pid, "1.0.0", [key]))
        self._connect_legacy_client()
        self._check_live_routes({key: "external"})
        source = self.root / "source" / "1.0.0" / pid
        original = (source / "plugin.json").read_bytes()
        rebuilt = self._unpack(source, "current", old=False)
        self.assertEqual((source / "plugin.json").read_bytes(), original)
        self.assertEqual(rebuilt[0].action_access_version, 1)
        self.assertEqual(rebuilt[0].action_access, {})
        current = self._load(rebuilt)
        self.assertFalse(self.agent.allows(old[key], "external"))
        self._check_scope(current[key], "manual", legacy=False)
        self._check_live_routes({key: "manual"})

    def test_restriction_survives_replacement_restart_and_old_connection(self):
        pid, key = "review", "review:run"
        initial = self._load(self._package(pid, "1.0.0", [key]))[key]
        self.assertTrue(self.agent.allows(initial, "external"))
        self.assertFalse(self.agent.allows(replace(initial), "external"))
        consumer_access = self.ctx.get_service("kernel.action_access")
        with self.assertRaises(NotAuthorizedError):
            consumer_access.restrict(pid, key, "external")
        with self.assertRaises(NotAuthorizedError):
            consumer_access.invocation("internal")
        command = self.shell.execute_command
        cached_restrict = self.ui.restrict
        self.ui.restrict(pid, key, "internal")
        self._check_scope(initial, "internal", legacy=True)
        package = self._package(pid, "1.1.0", [key], scopes={key: "external"})
        current = self._load(package)[key]
        self.assertFalse(self.agent.allows(initial, "internal"))
        self._check_scope(current, "internal", legacy=False)
        with self.agent.invocation("external", caller_id="prior", session_id="first"):
            with self.agent.invocation("internal"):
                self.assertFalse(self.agent.allows(current, "internal"))
                self.assertEqual(command(key).code, ErrorCode.NOT_AUTHORIZED.value)
                with self.assertRaises(NotAuthorizedError):
                    cached_restrict(pid, key, "external")
        self.ui.restrict(pid, key, "manual")
        self.kernel.shutdown()
        self._boot()
        restored = self._load(package)[key]
        self._check_scope(restored, "manual", legacy=False)
        self.ui.restrict(pid, key, "external")
        live = True
        with self.agent.invocation("external", valid=lambda: live):
            before = self.shell.execute_command(key)
            self.assertTrue(before.ok, before.message)
            live = False
            self.assertFalse(self.agent.allows(restored, "external"))
            self.assertEqual(self.shell.execute_command(key).code, ErrorCode.NOT_AUTHORIZED.value)
        after = self.shell.execute_command(key).result
        self.assertEqual(after["channel"], "manual")
        self.assertEqual(after["calls"], before.result["calls"] + 1)
