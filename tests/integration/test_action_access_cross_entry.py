"""4D: the same command and user grant through local, Agent and paired MCP entry points."""
from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path

from PyQt5.QtWidgets import QPushButton

from bandscope.builtin.agent.mcp import Protocol, wire_name
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import CORE_SHELL, CORE_WORKSPACE, EXT_AGENT_TOOLS
from bandscope.kernel.manifest import require_manifest_payload
from tests.plugins._official_support import boot_runtime, ensure_app, process_events
from tests.support.view_recipe import synthetic_npz


OWNER = "scope_lab"
MANUAL, INTERNAL, BOTH, NEW, RELAY = (
    f"{OWNER}:{name}" for name in ("local", "internal", "both", "new", "relay")
)
COMMANDS = (MANUAL, INTERNAL, BOTH, NEW)


class _Actions(BandScopePlugin):
    """The button, plugin and command-bound tools all enter the same handler."""

    def activate(self, ctx):
        self.calls = []
        self.shell = ctx.get_service(CORE_SHELL)
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.access = ctx.get_service("kernel.action_access")
        self.buttons = {}
        self.relays = []
        for key in COMMANDS:
            def record(page_id, *, _key=key):
                page = self.workspace.get_page(page_id)
                event = (_key, self.access.channel(), page.page_id, page.source_id)
                self.calls.append(event)
                return {"ok": True, "page_id": page.page_id, "ordinal": len(self.calls)}

            ctx.track(self.shell.register_command(key, key, record))
            button = QPushButton(key)
            button.clicked.connect(lambda checked=False, action=key: self.press(action))
            self.buttons[key] = button
            ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
                tool_id=key, title=key, description_plain="Record one page",
                command_id=key, op_class=AuthorizationClass.SENSITIVE,
                parameters_schema={"type": "object", "properties": {"page_id": {"type": "string"}},
                                   "required": ["page_id"]},
            ))
        # This tool is available to both callers. It does not own the target's grant.
        ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
            tool_id=RELAY, title=RELAY, description_plain="Click one button",
            handler=self.relay, op_class=AuthorizationClass.SENSITIVE,
            parameters_schema={"type": "object", "properties": {"action": {"type": "string"}},
                               "required": ["action"]},
        ))

    def press(self, key):
        self.last = self.shell.execute_command(key, page_id=self.page_id)

    def relay(self, args):
        self.relays.append(self.access.channel())
        self.last = None
        self.buttons[args["action"]].click()
        return {"ok": self.last.ok, "code": self.last.code, "result": self.last.result}

    def deactivate(self):
        for button in self.buttons.values():
            button.deleteLater()


class ActionAccessCrossEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.kernel, result = boot_runtime(root)
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.kernel.shutdown)
        self.assertTrue(result.ok and result.healthy, result.to_dict())
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.ui = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        self.rt.set_authorization_level("auto")
        session = self.rt.active_session()
        manifest = require_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": OWNER, "name": OWNER,
            "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "contributes": {"agent_tools": [*COMMANDS, RELAY]},
            "action_access": {"version": 1, "actions": {
                MANUAL: "manual", INTERNAL: "internal", BOTH: "external", RELAY: "external",
            }},
        }, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.plugin = _Actions()
        self.kernel.activate_plugin_object(self.plugin, plugin_id=OWNER, version=manifest.version,
                                           manifest=manifest, origin=PluginOrigin.LOCAL_UNSIGNED)
        path = root / "lab.npz"
        synthetic_npz(path, seed=18)
        load = self.plugin.shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(load.ok and load.result.ok, load)
        self.source = load.result.source_id
        self.rt.toggle_source(session.id, self.source, True)
        page = self.plugin.workspace.create_page(
            "builtin:generic_curve", source_id=self.source, open_view=True, activate=True,
            params={"base_curve": {"x_data": [0, 1, 2], "y_data": [33, 22, 11], "x_axis_key": "E"}},
        )
        self.assertTrue(page.ok, page)
        self.page = self.plugin.page_id = page.page_id
        self.ids = itertools.count(1)
        self._pair()

    def _pair(self):
        self.rt.confirm_mcp_pair = lambda prompt: True
        self.protocol = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        result = self._rpc("initialize", {
            "protocolVersion": "2025-11-25", "clientInfo": {"name": "scope-test", "version": "1"},
            "capabilities": {},
        })
        self.assertIn("result", result)
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _rpc(self, method, params=None):
        return self.protocol.receive({"jsonrpc": "2.0", "id": next(self.ids),
                                      "method": method, "params": params or {}})

    def _call(self, channel, name, args, *, request_id=None):
        if channel == "internal":
            return self.rt.execute_tool(name, args)
        params = {"name": name, "arguments": args}
        if request_id:
            params["_meta"] = {"bandscope/request_id": request_id}
        reply = self._rpc("tools/call", params)
        if "error" in reply:
            # Do not let a bad argument, an unpaired client or an internal error
            # satisfy a test for a tool hidden from the wire catalogue.
            self.assertEqual(reply["error"], {"code": -32602, "message": "Unknown tool"})
            return {"ok": False, "error_code": "unknown_tool"}
        body = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual(reply["result"]["isError"], not body["ok"])
        return body

    def _route(self, channel, key, route, token=None):
        args = {"page_id": self.page}
        token = token or f"write-{next(self.ids)}"
        if route == "wrapper":
            return self._call(channel, "run_plugin_action", {"tool_id": key, "params": args, "request_id": token})
        if route == "control":
            return self._call(channel, "operate_control", {
                "control_id": "tool:" + key, "page_id": self.page, "value": json.dumps(args), "request_id": token,
            })
        if route == "button":
            count = len(self.plugin.relays)
            result = self._call(channel, RELAY, {"action": key})
            self.assertEqual(self.plugin.relays[count:], [channel])
            return result
        return self._call(channel, wire_name(key) if route == "alias" else key, args, request_id=token)

    def _discovery(self, channel, visible):
        if channel == "external":
            tools = self._rpc("tools/list")["result"]["tools"]
            names = {item["name"] for item in tools}
            self.assertEqual({key for key in COMMANDS if wire_name(key) in names}, visible)
        else:
            self.assertEqual(set(self.rt.catalog()).intersection(COMMANDS), visible)
        actions = self._call(channel, "list_plugin_actions", {})
        self.assertTrue(actions["ok"], actions)
        self.assertEqual({item["tool_id"] for item in actions["tools"]}.intersection(COMMANDS), visible)
        controls = self._call(channel, "inspect_controls", {"section": "widgets", "page_id": self.page})
        self.assertTrue(controls["ok"], controls)
        ids = {item["id"] for item in controls["controls"]}
        self.assertEqual({key for key in COMMANDS if "tool:" + key in ids}, visible)
        for key in COMMANDS:
            desc = self._call(channel, "describe_plugin_action", {"tool_id": key})
            self.assertEqual(desc["ok"], key in visible, desc)
            if key not in visible:
                self.assertNotIn("tool", desc)

    def _assert_route(self, channel, key, route, allowed, token=None):
        before = list(self.plugin.calls)
        result = self._route(channel, key, route, token)
        self.assertEqual(result["ok"], allowed, (channel, key, route, result))
        if allowed:
            before.append((key, channel, self.page, self.source))
        else:
            code = result.get("error_code") or result.get("code")
            self.assertIn(code, ("unknown_tool", "not_authorized"), result)
        self.assertEqual(self.plugin.calls, before)

    def test_command_button_and_assistant_paths_use_the_same_page_and_scope(self):
        for key in COMMANDS:
            start = len(self.plugin.calls)
            self.plugin.buttons[key].click()
            self.assertTrue(self.plugin.last.ok)
            direct = self.plugin.shell.execute_command(key, page_id=self.page)
            self.assertTrue(direct.ok)
            self.assertEqual(self.plugin.calls[start:], [(key, "manual", self.page, self.source)] * 2)
        for channel, visible in (("internal", {INTERNAL, BOTH}), ("external", {BOTH})):
            self._discovery(channel, visible)
            for key in COMMANDS:
                for route in ("direct", "wrapper", "control", "button"):
                    with self.subTest(channel=channel, key=key, route=route):
                        self._assert_route(channel, key, route, key in visible)

    def test_connected_client_loses_cached_action_and_nested_button_after_restriction(self):
        self._assert_route("external", BOTH, "alias", True, "first")
        for route in ("wrapper", "control"):
            reply = self._route("external", BOTH, route, "first")
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(len(self.plugin.calls), 1)
        self.ui.restrict(OWNER, BOTH, "internal")
        self._discovery("external", set())
        for route in ("alias", "direct", "wrapper", "control", "button"):
            self._assert_route("external", BOTH, route, False, "first")
        self._assert_route("internal", BOTH, "wrapper", True, "second")
        self.ui.restrict(OWNER, BOTH, "manual")
        self._discovery("internal", {INTERNAL})
        for route in ("direct", "wrapper", "control", "button"):
            self._assert_route("internal", BOTH, route, False, "second")
        self.plugin.buttons[BOTH].click()
        self.assertEqual(self.plugin.calls[-1], (BOTH, "manual", self.page, self.source))

    def test_pending_rejected_and_approved_requests_are_distinct_from_pairing(self):
        self.rt.set_authorization_level("ask")
        self._pair()
        for channel in ("internal", "external"):
            before = list(self.plugin.calls)
            prompts = []
            pending = len(self.rt.pending_confirmations())
            self.rt.confirm_callback = None
            waiting = self._route(channel, BOTH, "direct")
            self.assertEqual(waiting["error_code"], "confirmation_required")
            self.assertEqual(len(self.rt.pending_confirmations()), pending + 1)
            self.rt.confirm_callback = lambda prompt: prompts.append(prompt) or False
            rejected = self._route(channel, BOTH, "wrapper")
            self.assertEqual(rejected["error_code"], "confirmation_required")
            self.assertEqual(len(prompts), 1)
            self.assertEqual(self.plugin.calls, before)
            self.rt.confirm_callback = lambda prompt: prompts.append(prompt) or True
            self._assert_route(channel, BOTH, "wrapper", True)
            self.assertEqual(len(prompts), 2)

    def test_connection_revoked_during_confirmation_cannot_commit_or_replay(self):
        self.rt.set_authorization_level("ask")
        self._pair()
        confirmations = []

        def revoke(prompt):
            confirmations.append(prompt)
            self.protocol.session.revoke()
            return True

        self.rt.confirm_callback = revoke
        for _ in range(2):
            reply = self._rpc("tools/call", {
                "name": "run_plugin_action",
                "arguments": {"tool_id": BOTH, "params": {"page_id": self.page}, "request_id": "revoke"},
            })
            self.assertEqual(reply["error"]["code"], -32002)
        self.assertEqual(len(confirmations), 1)
        self.assertEqual(self.plugin.calls, [])
        self.plugin.buttons[BOTH].click()
        self.assertEqual(self.plugin.calls, [(BOTH, "manual", self.page, self.source)])
