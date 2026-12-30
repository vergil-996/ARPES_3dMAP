"""4D：同一组定标贡献经菜单、普通代理、内置运行时及本机 MCP 协议重放。"""
from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.mcp import Protocol, wire_name
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_CALIBRATION_SOLVERS, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import validate_manifest_payload
from tests.support.view_recipe import synthetic_npz

LIST = "builtin.calibration:list_calibration_solvers"
PREVIEW = "builtin.calibration:preview_calibration"
COMMIT = "builtin.calibration:request_calibration_commit"
CANCEL = "builtin.calibration:cancel_calibration"
MANUAL = "lab_axes:local"
INTERNAL = "lab_axes:internal"
EXTERNAL = "lab_axes:shared"
SCOPES = {MANUAL: "manual", INTERNAL: "internal", EXTERNAL: "external"}
DELTA = {"X": .125, "Y": -.25, "E": .0625}


class _Lab(BandScopePlugin):
    def activate(self, ctx):
        self.calls = []
        access = ctx.get_service("kernel.action_access")

        def solve(request, sid):
            self.calls.append((sid, access.channel(), request["source_id"], request["data_generation"]))
            return {
                "kind": "both",
                "axes": {role: request["axes"][role] + step for role, step in DELTA.items()},
                "units": request["units"], "evidence": {"method": "known_offsets"},
            }

        for key in SCOPES:
            ctx.extensions.register(
                EXT_CALIBRATION_SOLVERS, key, lambda req, *, key=key: solve(req, key),
                version="1.0", accepts=">=1,<2", entry=key.split(":")[1], display_name=key,
            )


class _Consumer(BandScopePlugin):
    def activate(self, ctx):
        self.shell = ctx.get_service("core.shell")
        self.workspace = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.changes, self.applied, self.remaps = [], [], []
        ctx.subscribe("data.source_loaded", self.changes.append)
        ctx.subscribe("builtin.calibration.applied", self.applied.append)
        ctx.subscribe("builtin.crop_selection.committed", self.remaps.append)


class CalibrationCrossEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=root / "kernel", load_external_plugins=False)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.agent.set_authorization_level("auto")
        self.session = self.agent.active_session()
        self.admin = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        self.calibration = self.kernel.active_instance("builtin.calibration")
        self.host = self.calibration.plugin.runtime
        self.decisions = []
        self.host.confirm_calibration = self.approve

        parsed = validate_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0",
            "name": "校准测试", "id": "lab_axes", "entry_point": "entry:Plugin", "version": "1.0.0",
            "extensions": {"contributes": [
                {"point": EXT_CALIBRATION_SOLVERS, "id": key, "version": "1.0",
                 "accepts": ">=1,<2", "entry": key.split(":")[1]} for key in SCOPES
            ]},
            "action_access": {"version": 1, "actions": SCOPES},
        })
        self.assertTrue(parsed.ok, parsed.message)
        self.lab = _Lab()
        self.kernel.activate_plugin_object(self.lab, plugin_id="lab_axes", manifest=parsed.manifest, version="1.0.0")
        self.client = _Consumer()
        self.kernel.activate_plugin_object(self.client, plugin_id="lab_client", version="1.0.0")
        self.ws = self.client.workspace
        for i, name in enumerate(("a", "b")):
            path = root / (name + ".npz")
            synthetic_npz(path, seed=i, descending=bool(i))
            source = self.local("builtin.data.load_source", path=str(path), auto_open=False)
            self.assertTrue(source.ok, source)
            page = self.ws.create_page("builtin:home", source_id=source.source_id, open_view=True, activate=True)
            self.assertTrue(page.ok, page)
            setattr(self, name, page)
            added = self.client.crop.commit_selection_update(page.page_id, bounds=[-.6, .2, -.5, 1., -.25, .5])
            self.assertTrue(added["ok"], added)
        self.target = {"source_id": self.b.source_id, "page_id": self.b.page_id}
        self.agent.toggle_source(self.session.id, self.a.source_id, False)
        self.agent.toggle_source(self.session.id, self.b.source_id, True)
        self.client.changes.clear()
        self.client.remaps.clear()
        self.original = self.states()

    def approve(self, preview):
        self.decisions.append(preview)
        return True

    def states(self):
        result = []
        for page in (self.a, self.b):
            snap = self.client.data.capture_view_data(
                page_id=page.page_id, scope="source_raw", include_source_transforms=False,
            )
            self.assertEqual(snap.source_id, page.source_id)
            box = self.client.crop.get_selection_snapshot(page.page_id)
            result.append({"generation": snap.data_generation, "intensity": snap.array.tobytes(),
                           "coords": {axis.role: np.asarray(axis.values).tolist() for axis in snap.axes},
                           "units": {axis.role: axis.unit for axis in snap.axes},
                           "bounds": box["bounds"], "revision": box["revision"]})
        return result

    def unchanged(self):
        self.assertEqual(self.states(), self.original)
        self.assertFalse(self.client.changes or self.client.applied or self.client.remaps)

    def committed_once(self, channel):
        a, b = self.states()
        old = self.original[1]
        self.assertEqual(a, self.original[0])
        self.assertEqual(old["intensity"], b["intensity"])
        self.assertEqual(old["units"], b["units"])
        self.assertGreater(b["generation"], old["generation"])
        self.assertEqual(b["revision"], old["revision"] + 1)
        for role, values in old["coords"].items():
            np.testing.assert_allclose(b["coords"][role], np.array(values) + DELTA.get(role, 0.), atol=1e-7)
        np.testing.assert_allclose(b["bounds"], np.array(old["bounds"]) + np.repeat(list(DELTA.values()), 2))
        self.assertEqual(self.lab.calls, [(EXTERNAL, channel, self.b.source_id, old["generation"])])
        self.assertEqual(len(self.decisions), 1)
        self.assertEqual(self.decisions[0]["source_id"], self.b.source_id)
        self.assertEqual(self.decisions[0]["evidence"], {"method": "known_offsets"})
        self.assertEqual([e["source_id"] for e in self.client.changes], [self.b.source_id])
        self.assertEqual([e["page_id"] for e in self.client.remaps], [self.b.page_id])
        self.assertEqual([e["data_generation"] for e in self.client.applied], [b["generation"]])

    def local(self, name, **kwargs):
        result = self.client.shell.execute_command(name, **kwargs)
        self.assertTrue(result.ok, result)
        return result.result

    def internal(self, name, **kwargs):
        return self.agent.execute_tool(name, kwargs, session_id=self.session.id)

    def pair(self):
        self.agent.confirm_mcp_pair = lambda _: True
        self.protocol = Protocol(self.agent._approve_mcp_client, self.agent._report_mcp_tool)
        self.rpc_ids = itertools.count(1)
        reply = self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                        "clientInfo": {"name": "Calibration", "version": "1"}})
        self.assertIn("result", reply)
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.protocol.session.sources, frozenset({self.b.source_id}))
        names = {tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertTrue({wire_name(k) for k in (LIST, PREVIEW, COMMIT, CANCEL)}.issubset(names))

    def rpc(self, method, params=None):
        return self.protocol.receive({"jsonrpc": "2.0", "method": method,
                                      "params": params or {}, "id": next(self.rpc_ids)})

    def external(self, name, *, operation=None, **kwargs):
        params = {"name": wire_name(name), "arguments": kwargs}
        if operation:
            params["_meta"] = {"bandscope/request_id": operation}
        reply = self.rpc("tools/call", params)
        if "error" in reply:
            return {"ok": False, "rpc_error": reply["error"]["code"]}
        body = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual(body["ok"], not reply["result"]["isError"])
        return body

    def candidate(self, call):
        response = call(PREVIEW, solver_id=EXTERNAL, **self.target)
        self.assertTrue(response["ok"], response)
        preview = response["result"]
        self.assertFalse(preview["committed"])
        self.assertEqual(preview["expected_generation"], self.original[1]["generation"])
        self.unchanged()
        return {**self.target, "candidate_id": preview["candidate_id"]}

    def test_canvas_action(self):
        ctx = self.kernel.active_instance("builtin.canvas").context
        slot, = [s for s in ctx.contributions(EXT_UI_SLOTS) if s.item_id == "builtin.calibration:solver"]
        hit = dict(self.target, view_id=self.b.view_id)
        ctx.publish("builtin.canvas.context_menu_requested", hit)
        action = slot.action_factory(self.calibration.context)
        ctx.publish("builtin.canvas.context_menu_closed", hit)
        options = {a.property("solver_id"): a for a in action.menu().actions()}
        self.assertEqual(set(options), set(SCOPES))
        self.ws.switch_source(self.a.source_id)
        options[EXTERNAL].trigger()
        self.committed_once("manual")

    def test_ordinary_plugin(self):
        preview = self.local(PREVIEW, solver_id=EXTERNAL, **self.target)
        self.unchanged()
        self.ws.switch_source(self.a.source_id)
        result = self.local(COMMIT, candidate_id=preview["candidate_id"], **self.target)
        self.assertTrue(result["committed"], result)
        self.assertFalse(self.local(COMMIT, candidate_id=preview["candidate_id"], **self.target)["ok"])
        self.committed_once("manual")

    def test_internal_agent_approved_and_same_operation_replayed(self):
        args = self.candidate(self.internal)
        self.ws.switch_source(self.a.source_id)
        request = dict(tool_id=COMMIT, params=args, request_id="agent-commit")
        first = self.internal("run_plugin_action", **request)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["result"]["committed"])
        self.assertEqual(self.internal("run_plugin_action", **request)["result"], first["result"])
        self.assertFalse(self.internal(COMMIT, **args)["ok"])
        self.committed_once("internal")

    def test_paired_mcp_approved_direct_wrapper_replay_and_conflict(self):
        self.pair()
        args = self.candidate(self.external)
        self.ws.switch_source(self.a.source_id)
        first = self.external(COMMIT, **args, operation="mcp-commit")
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["result"]["committed"])
        same = self.external("run_plugin_action", tool_id=COMMIT, params=args, request_id="mcp-commit")
        self.assertEqual(same["result"], first["result"])
        conflict = self.external(COMMIT, operation="mcp-commit", **dict(args, candidate_id="other"))
        self.assertEqual(conflict["error_code"], "request_conflict")
        self.assertFalse(self.external(COMMIT, operation="another", **args)["ok"])
        self.admin.restrict("builtin.calibration", COMMIT, "manual")
        self.assertNotIn(wire_name(COMMIT), {t["name"] for t in self.rpc("tools/list")["result"]["tools"]})
        for name, payload in (
            (COMMIT, dict(args, operation="mcp-commit")),
            ("run_plugin_action", dict(tool_id=COMMIT, params=args, request_id="mcp-commit")),
            ("operate_control", dict(control_id="tool:" + COMMIT, page_id=self.b.page_id,
                                     value=json.dumps(args), request_id="mcp-commit")),
        ):
            self.assertFalse(self.external(name, **payload)["ok"])
        self.committed_once("external")

    def test_manual_internal_external_matrix_blocks_hidden_direct_and_wrapped_solver(self):
        self.pair()
        self.assertEqual({c["solver_id"] for c in self.local(LIST)["solvers"]}, set(SCOPES))
        for call, expected in ((self.internal, {INTERNAL, EXTERNAL}), (self.external, {EXTERNAL})):
            listing = call(LIST)
            self.assertTrue(listing["ok"], listing)
            self.assertEqual({c["solver_id"] for c in listing["result"]["solvers"]}, expected)
            for solver in set(SCOPES) - expected:
                args = dict(self.target, solver_id=solver)
                self.assertFalse(call(PREVIEW, **args)["ok"])
                self.assertFalse(call("run_plugin_action", tool_id=PREVIEW, params=args,
                                      request_id="deny-" + solver)["ok"])
                self.assertFalse(call("operate_control", control_id="tool:" + PREVIEW,
                                      value=json.dumps(args), page_id=self.b.page_id,
                                      request_id="deny-control-" + solver)["ok"])
            self.assertFalse(call(PREVIEW, solver_id=EXTERNAL, source_id=self.a.source_id,
                                  page_id=self.a.page_id)["ok"])
        self.assertFalse(self.lab.calls)
        self.assertTrue(self.internal(PREVIEW, solver_id=INTERNAL, **self.target)["ok"])
        self.assertTrue(self.local(PREVIEW, solver_id=MANUAL, **self.target)["ok"])
        self.assertEqual([entry[:2] for entry in self.lab.calls], [(INTERNAL, "internal"), (MANUAL, "manual")])
        self.unchanged()

    def test_solver_only_and_no_forged_confirmation(self):
        self.pair()
        for call in (self.internal, self.external):
            args = self.candidate(call)
            self.assertFalse(call(COMMIT, **args, confirmed=True)["ok"])
            self.assertFalse(self.local(COMMIT, **args)["ok"])
            self.admin.restrict("builtin.calibration", COMMIT, "manual")
            self.assertFalse(call(COMMIT, **args)["ok"])
            self.assertFalse(call("run_plugin_action", tool_id=COMMIT, params=args, request_id="limited")["ok"])
            self.assertTrue(call(CANCEL, **args)["ok"])
            self.admin.restrict("builtin.calibration", COMMIT, "external")
        self.assertFalse(self.decisions)
        self.unchanged()

    def test_pending_then_decline_never_commits(self):
        self.pair()
        for call in (self.internal, self.external):
            args = self.candidate(call)
            self.host.confirm_calibration = lambda _: None
            pending = call(COMMIT, **args)
            self.assertEqual(pending["result"]["status"], "pending_confirmation", pending)
            self.host.confirm_calibration = lambda _: False
            declined = call(COMMIT, **args)
            self.assertEqual(declined["result"]["code"], "cancelled")
            self.host.confirm_calibration = self.approve
            self.assertFalse(call(COMMIT, **args)["ok"])
        self.assertFalse(self.decisions)
        self.unchanged()

    def test_pending_resubmission_and_control_forwarding_use_original_origin(self):
        self.pair()
        args = self.candidate(self.external)
        self.host.confirm_calibration = lambda _: None
        self.assertEqual(self.external(COMMIT, **args, operation="pending")["result"]["status"],
                         "pending_confirmation")
        self.unchanged()
        self.host.confirm_calibration = self.approve
        forwarded = self.external("operate_control", control_id="tool:" + COMMIT,
                                  value=json.dumps(args), page_id=self.b.page_id, request_id="pending")
        self.assertTrue(forwarded["ok"], forwarded)
        self.assertTrue(self.external(COMMIT, **args, operation="pending")["ok"])
        self.committed_once("external")

    def test_changed_algorithm_scope_invalidates_two_pending_previews(self):
        self.pair()
        internal = self.candidate(self.internal)
        external = self.candidate(self.external)
        self.admin.restrict("lab_axes", EXTERNAL, "manual")
        for call, args in ((self.external, external), (self.internal, internal)):
            visible = {c["solver_id"] for c in call(LIST)["result"]["solvers"]}
            self.assertNotIn(EXTERNAL, visible)
            self.assertFalse(call(COMMIT, **args)["ok"])
            self.assertFalse(call(PREVIEW, solver_id=EXTERNAL, **self.target)["ok"])
        self.assertEqual(len(self.lab.calls), 2)
        self.assertFalse(self.decisions)
        self.unchanged()

    def test_revoked_pair_during_approval_blocks_commit_and_retry(self):
        self.pair()
        args = self.candidate(self.external)

        def approve_and_disconnect(preview):
            self.protocol.session.revoke()
            return self.approve(preview)

        self.host.confirm_calibration = approve_and_disconnect
        self.assertEqual(self.external(COMMIT, operation="drop", **args)["rpc_error"], -32002)
        self.assertEqual(len(self.decisions), 1)
        self.assertEqual(self.external(COMMIT, operation="drop", **args)["rpc_error"], -32002)
        self.pair()
        self.assertFalse(self.external(COMMIT, operation="drop", **args)["ok"])
        self.unchanged()

    def test_withdrawn_session_source_during_internal_approval_blocks_write(self):
        args = self.candidate(self.internal)

        def approve_and_withdraw(preview):
            self.agent.toggle_source(self.session.id, self.b.source_id, False)
            return self.approve(preview)

        self.host.confirm_calibration = approve_and_withdraw
        result = self.internal(COMMIT, **args)
        self.assertEqual(len(self.decisions), 1)
        self.assertFalse(result["ok"], result)
        self.unchanged()
