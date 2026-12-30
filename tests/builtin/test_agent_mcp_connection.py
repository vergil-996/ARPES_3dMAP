"""MCP client consent, connection-scoped references and write retry identity."""
from __future__ import annotations

import base64
import hashlib
import itertools
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.mcp import McpSession, Protocol, approve_client, wire_name
from bandscope.builtin.agent.tools import TOOLS
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_AGENT_TOOLS
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import validate_manifest_payload
from tests.support.view_recipe import synthetic_npz


def _initialize(client="local-test"):
    return {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": client, "version": "1"},
    }


class _Client:
    def __init__(self, exchange):
        self.exchange = exchange
        self.ids = itertools.count(1)

    def send(self, method, params=None, *, notify=False):
        packet = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            packet["id"] = next(self.ids)
        return self.exchange(packet)

    def initialize(self):
        result = self.send("initialize", _initialize())["result"]
        self.send("notifications/initialized", notify=True)
        return result

    def call(self, name, *, meta=None, **args):
        params = {"name": name, "arguments": args}
        if meta is not None:
            params["_meta"] = meta
        return self.send("tools/call", params)


def _body(reply):
    return json.loads(reply["result"]["content"][0]["text"])


class ClientConsentTests(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(id="s1", title="analysis", target=None, project_id="my_project")
        self.runtime = SimpleNamespace(
            _closed=False, auth_generation=0, binding_generation=lambda sid: 0,
            active_session=lambda: self.session, selected_sources=lambda sid: ["data-a"],
            export_dir=None, auth=SimpleNamespace(level_value=lambda: "ask"),
            confirm_mcp_pair=None, mcp_pair_fallback=None, confirm_mcp_image=None,
            _register_mcp_pair=Mock(), execute_tool=Mock(), take_image=Mock(),
            mcp_tools=lambda *, grant: {"observe_plot": TOOLS["observe_plot"], "preview": TOOLS["preview"]},
            pair_mcp_session=lambda client: McpSession(self.runtime, client),
        )
        self.report = Mock()
        self.protocol = Protocol(lambda name: approve_client(self.runtime, name), self.report)
        self.client = _Client(self.protocol.receive)

    def test_pairing_is_a_separate_fail_closed_decision(self):
        rt = self.runtime
        rt.confirm_callback = Mock(return_value=True)  # A chat confirmation in progress.
        for callback in (None, Mock(return_value=False), Mock(side_effect=RuntimeError("closed"))):
            rt.confirm_mcp_pair = callback
            self.assertEqual(self.client.send("initialize", _initialize())["error"]["code"], -32001)
            self.assertEqual(self.client.send("tools/list")["error"]["code"], -32002)
        rt.confirm_callback.assert_not_called()
        rt._register_mcp_pair.assert_not_called()
        rt.confirm_mcp_pair = Mock(return_value=True)
        response = self.client.send("initialize", _initialize("client\n<b>"))
        self.assertIn("result", response)
        text = rt.confirm_mcp_pair.call_args.args[0]
        for value in ("client", "analysis", "ask", "data-a", "my_project"):
            self.assertIn(value, text)
        self.assertNotIn("<b>", text)
        self.assertEqual(self.client.send("tools/list")["error"]["code"], -32002)
        self.client.send("notifications/initialized", notify=True)
        grant = self.protocol.session
        rt._register_mcp_pair.assert_called_once_with("s1", grant)
        self.assertEqual(grant.sources, frozenset({"data-a"}))
        grant.revoke()
        self.assertEqual(grant.available(), {})
        self.assertEqual(self.client.send("tools/list")["error"]["code"], -32002)

    def test_changes_during_consent_do_not_authorize_new_scope(self):
        def change_project(prompt):
            self.session.project_id = "another"
            return True

        def change_session(prompt):
            self.session = SimpleNamespace(id="s2", title="other", target=None, project_id="")
            return True

        for confirm in (change_project, change_session):
            self.runtime.confirm_mcp_pair = confirm
            self.assertEqual(self.client.send("initialize", _initialize())["error"]["code"], -32001)
        self.runtime._register_mcp_pair.assert_not_called()

    def test_explicit_denial_is_not_overridden_by_legacy_host_callback(self):
        rt = self.runtime
        rt.mcp_pair_fallback = Mock(return_value=True)
        rt.confirm_mcp_pair = Mock(return_value=False)
        self.assertEqual(self.client.send("initialize", _initialize())["error"]["code"], -32001)
        rt.mcp_pair_fallback.assert_not_called()
        rt.confirm_mcp_pair = None
        self.client.initialize()
        self.assertEqual(rt.mcp_pair_fallback.call_args.args[0]["kind"], "mcp_pair")

    def test_image_confirmation_and_delivery_are_distinct(self):
        rt = self.runtime
        rt.confirm_mcp_pair = lambda prompt: True
        self.client.initialize()
        for confirm in (None, Mock(return_value=False), Mock(side_effect=RuntimeError("closed"))):
            rt.confirm_mcp_image = confirm
            self.assertEqual(_body(self.client.call("observe_plot"))["error_code"], "image_declined")
        rt.execute_tool.assert_not_called()
        rt.confirm_mcp_image = Mock(return_value=True)
        rt.execute_tool.return_value = {"ok": True, "image_id": "img"}
        png = b"\x89PNG\r\n\x1a\n"
        rt.take_image.side_effect = [png, None]
        reply = self.client.call("preview", image=True, result_id="test")
        text, image = reply["result"]["content"]
        self.assertEqual(json.loads(text["text"])["image_id"], "img")
        self.assertEqual(base64.b64decode(image["data"]), png)
        self.assertEqual(image["mimeType"], "image/png")
        grant = self.protocol.session
        rt.take_image.assert_called_once_with("img", caller_id=grant.connection_id, session_id="s1")
        reply = self.client.call("observe_plot")
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(_body(reply)["error_code"], "image_unavailable")
        self.assertEqual(self.report.call_args.args[2]["error_code"], "image_unavailable")
        self.assertEqual(rt.confirm_mcp_image.call_count, 2)

    def test_revoke_during_image_confirmation_stops_dispatch(self):
        self.runtime.confirm_mcp_pair = lambda prompt: True
        self.client.initialize()

        def revoke(prompt):
            self.protocol.session.revoke()
            return True

        self.runtime.confirm_mcp_image = revoke
        self.assertEqual(self.client.call("observe_plot")["error"]["code"], -32002)
        self.runtime.execute_tool.assert_not_called()
        self.runtime.take_image.assert_not_called()

    def test_external_id_is_separate_from_rpc_id_and_tool_arguments(self):
        self.runtime.confirm_mcp_pair = lambda prompt: True
        self.client.initialize()
        for bad_id in (False, 0, None, " ", "a" * 129):
            error = self.client.call("preview", meta={"bandscope/request_id": bad_id})["error"]
            self.assertEqual(error["code"], -32602)
        execute = self.runtime.execute_tool
        execute.assert_not_called()
        execute.return_value = {"ok": True}
        self.client.call("preview", result_id="r")
        self.assertIsNone(execute.call_args.kwargs["mcp_request_id"])
        self.client.call("preview", result_id="r", meta={"bandscope/request_id": "id-1"})
        self.assertEqual(execute.call_args.args, ("preview", {"result_id": "r"}))
        self.assertEqual(execute.call_args.kwargs["mcp_request_id"], "id-1")
        self.assertIs(execute.call_args.kwargs["mcp_grant"], self.protocol.session)

    def test_wire_names_do_not_redirect_after_catalog_change(self):
        names = ["a:b", "a.b", "a_b", "ab:" + "x" * 140, "lab:量谱", wire_name("a:b")]
        catalog = dict.fromkeys(names, TOOLS["get_workspace"])
        self.runtime.mcp_tools = lambda *, grant: catalog
        self.runtime.execute_tool.return_value = {"ok": True}
        self.runtime.confirm_mcp_pair = lambda prompt: True
        self.client.initialize()
        visible = [item["name"] for item in self.client.send("tools/list")["result"]["tools"]]
        self.assertEqual(len(set(visible)), len(names))
        for canonical, alias in zip(names, visible):
            self.assertRegex(alias, r"^[A-Za-z0-9_.-]{1,128}$")
            self.client.call(alias)
            self.assertEqual(self.runtime.execute_tool.call_args.args[0], canonical)
        del catalog["a:b"]
        self.assertEqual(self.client.call(visible[0])["error"]["code"], -32602)
        self.assertEqual(self.runtime.execute_tool.call_count, len(names))
        self.client.call(visible[-1])
        self.assertEqual(self.runtime.execute_tool.call_args.args[0], names[-1])

    def test_baseline_requires_a_complete_current_connection_read(self):
        self.runtime.confirm_mcp_pair = lambda prompt: True
        self.runtime.mcp_tools = lambda *, grant: {"read_project_file": TOOLS["read_project_file"]}
        self.client.initialize()
        grant = self.protocol.session
        text = "a = '光谱'\n"
        digest = hashlib.sha256(text.encode()).hexdigest()
        args = dict(project_id="my_project", path="entry.py")
        for payload, valid in (({"content": text}, True), ({"content": text, "truncated": True}, False),
                               ({"content": text[:3]}, False), ({"content": text}, True)):
            self.runtime.execute_tool.return_value = dict(ok=True, **args, **payload, file_digest=digest)
            reply = _body(self.client.call("read_project_file", **args))
            self.assertIs(reply["complete"], valid)
            self.assertIs(grant.has_file_baseline(**args, baseline=digest), valid)
        grant.revoke()
        self.assertFalse(grant.has_file_baseline(**args, baseline=digest))


class _CountingPlugin(BandScopePlugin):
    def activate(self, ctx):
        self.calls = []
        access = ctx.get_service("kernel.action_access")

        def invoke(name):
            self.calls.append((name, access.channel()))
            return {"ok": True, "calls": len(self.calls)}

        for tool_id in ("lab_f:manual", "lab_f:internal", "lab_f:external", "lab_f:new"):
            ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
                tool_id=tool_id, title=tool_id, description_plain=tool_id,
                op_class=AuthorizationClass.SENSITIVE, handler=lambda args, key=tool_id: invoke(key),
                parameters_schema={"type": "object", "properties": {}},
            ))


class RuntimeConnectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        (self.root / "settings").mkdir()
        (self.root / "settings/builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.root / "derived")}), encoding="utf-8"
        )
        self.kernel = KernelRuntime(data_root=self.root)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.original = self.rt.active_session()

    def _pair(self):
        self.rt.confirm_mcp_pair = lambda prompt: True
        protocol = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        client = _Client(protocol.receive)
        client.initialize()
        return client, protocol.session

    def _source(self):
        path = self.root / "source.npz"
        synthetic_npz(path, seed=41)
        loaded = self.rt.shell.execute_command("builtin.data.load_source", path=str(path))
        self.assertTrue(loaded.ok and loaded.result.ok, loaded)
        sid = loaded.result.source_id
        self.rt.toggle_source(self.original.id, sid, True)
        page = self.rt.workspace.create_page(
            "builtin:home", source_id=sid, params={"frame_index": 0}, open_view=False, activate=False,
        )
        self.assertTrue(page.ok, page)
        return sid, page.page_id

    def test_switching_session_records_once_under_original_identity(self):
        client, grant = self._pair()
        other = self.rt.create_session("B", persist=False)
        before = len(self.original.entries), len(other.entries)
        self.assertTrue(_body(client.call("get_workspace"))["ok"])
        self.assertEqual((len(self.original.entries), len(other.entries)), (before[0] + 1, before[1]))
        entry = self.original.entries[-1]
        self.assertEqual((entry["origin"], entry["client"], entry["name"]), ("mcp", "local-test", "get_workspace"))
        self.rt.close_session(self.original.id)
        self.assertFalse(grant.active)
        self.assertEqual(client.send("tools/list")["error"]["code"], -32002)
        self.assertFalse(self.rt.mcp_status()["clients"])

    def test_upgrade_does_not_grant_access_and_source_withdrawal_stops_reads(self):
        sid, pid = self._source()
        self.rt.set_authorization_level("ask")
        client, grant = self._pair()
        self.assertEqual(grant.level, "ask")
        self.assertFalse(_body(client.call("get_workspace"))["ok"])
        self.rt.set_authorization_level("auto")
        denied = client.call("get_workspace")
        self.assertTrue("error" in denied or denied["result"]["isError"], denied)
        client, grant = self._pair()
        self.assertEqual(grant.sources, frozenset({sid}))
        self.assertTrue(_body(client.call("describe_page", page_id=pid))["ok"])
        self.rt.toggle_source(self.original.id, sid, False)
        denied = client.call("describe_page", page_id=pid)
        self.assertTrue("error" in denied or denied["result"]["isError"], denied)

    def test_existing_project_write_requires_the_bound_file_read_on_this_connection(self):
        project = "lab_f"
        manifest = {"manifest_version": 2, "api_version": "2.0", "id": project, "name": "MCP test",
                    "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
                    "action_access": {"version": 1, "actions": {}}}
        created = self.rt.projects.write_file(project, "plugin.json", json.dumps(manifest))
        self.assertTrue(created["ok"], created)
        self.original.work_mode = "authoring"
        self.original.project_id = project
        client, grant = self._pair()
        path = self.rt.projects.project_dir(project) / "entry.py"
        initial = path.read_bytes()
        args = {"project_id": project, "path": "entry.py"}
        digest = hashlib.sha256(initial).hexdigest()
        for i, baseline in enumerate(("", digest)):
            reply = client.call("write_project_file", **args, content="# partial", baseline=baseline,
                                request_id=f"missing-{i}")
            self.assertTrue("error" in reply or reply["result"]["isError"], reply)
            self.assertEqual(path.read_bytes(), initial)
        read = _body(client.call("read_project_file", **args))
        self.assertTrue(read["complete"], read)
        self.assertEqual(read["file_digest"], digest)
        self.assertEqual(read["content"].encode(), initial)
        self.assertEqual(client.call("read_project_file", **args, start_line=1)["error"]["code"], -32602)
        changed = read["content"] + "# checked\n"
        written = _body(client.call("write_project_file", **args, content=changed, baseline=digest, request_id="edit"))
        self.assertTrue(written["ok"], written)
        self.assertEqual(path.read_text(encoding="utf-8"), changed)
        replay = _body(client.call("write_project_file", **args, content=changed, baseline=digest, request_id="edit"))
        self.assertEqual(replay["revision"], written["revision"])
        blocked = _body(client.call("delete_project_file", **args, baseline=written["file_digest"], request_id="delete"))
        self.assertEqual(blocked["reason"], "complete_file_read_required")
        self.assertTrue(path.exists())
        grant.revoke()
        client, _ = self._pair()
        reply = client.call("write_project_file", **args, content="# stale", baseline=written["file_digest"],
                            request_id="old-connection")
        self.assertTrue("error" in reply or reply["result"]["isError"], reply)
        self.assertEqual(path.read_text(encoding="utf-8"), changed)

    def test_bound_source_less_curve_exports_exact_values_inside_approved_directory(self):
        values = [33, 22, 11]
        curve = self.rt.workspace.create_page("builtin:generic_curve", params={
            "base_curve": {"curve_kind": "builtin:generic_curve", "label": "F", "xlabel": "E (eV)",
                           "x_axis_key": "E", "x_data": [0, 1, 2], "y_data": values},
        }, open_view=False, activate=False)
        self.assertTrue(curve.ok, curve)
        sid, _ = self._source()
        self.rt.toggle_source(self.original.id, sid, False)
        self.assertTrue(self.rt.set_session_target(self.original.id, "", curve.page_id)["ok"])
        folder = self.root / "out"
        folder.mkdir()
        self.rt.set_export_directory(folder)
        self.rt.set_authorization_level("always")
        client, grant = self._pair()
        self.assertEqual(grant.sources, frozenset())
        self.assertEqual(grant.pages, frozenset({curve.page_id}))
        action = "builtin.export:export_page"
        args = dict(page_id=curve.page_id, format_id="npz")
        for i, scope in enumerate((None, "displayed_current", "page_raw")):
            path = folder / f"{i}.npz"
            payload = dict(args, target_path=str(path))
            if scope:
                payload["scope"] = scope
            response = client.call("run_plugin_action", tool_id=action, params=payload, request_id=f"export-{i}")
            self.assertTrue(_body(response)["ok"], response)
            with np.load(path, allow_pickle=False) as archive:
                np.testing.assert_array_equal(archive["intensity"], values)
        outside = self.root / "outside.npz"
        denied = _body(client.call(wire_name(action), **args, target_path=str(outside)))
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertFalse(outside.exists())
        self.rt.set_export_directory(self.root)
        self.assertEqual(client.send("tools/list")["error"]["code"], -32002)

    def test_hidden_file_tools_cannot_be_described_or_called_via_wrapper(self):
        self.original.project_id = "lab_f"
        client, _ = self._pair()
        for name in ("search_project_files", "edit_project_file"):
            self.assertEqual(client.call(name)["error"]["code"], -32602)
            self.assertFalse(_body(client.call("describe_plugin_action", tool_id=name))["ok"])
            rejected = client.call("run_plugin_action", tool_id=name, request_id="blocked-" + name)
            self.assertFalse(_body(rejected)["ok"])
        desc = _body(client.call("describe_plugin_action", tool_id="read_project_file"))
        self.assertEqual(set(desc["tool"]["parameters_schema"]["properties"]), {"project_id", "path"})

    def test_calibration_submission_does_not_accept_client_supplied_approval(self):
        sid, pid = self._source()
        client, _ = self._pair()
        tools = {t["name"]: t["inputSchema"] for t in client.send("tools/list")["result"]["tools"]}
        preview = "builtin.calibration:preview_calibration"
        request = "builtin.calibration:request_calibration_commit"
        cancel = "builtin.calibration:cancel_calibration"
        for name in (preview, request, cancel):
            fields = tools[wire_name(name)]["properties"]
            self.assertTrue({"source_id", "page_id"}.issubset(fields))
            self.assertNotIn("confirmed", fields)
        confirm = Mock(return_value=True)
        self.kernel.active_instance("builtin.calibration").plugin.runtime.confirm_calibration = confirm
        target = dict(candidate_id="not-a-candidate", source_id=sid, page_id=pid)
        for name in (request, cancel):
            invalid = client.call(wire_name(name), **target, confirmed=True)
            self.assertEqual(invalid["error"]["code"], -32602)
            wrapped = client.call("run_plugin_action", tool_id=name, request_id="no-approval",
                                  params=dict(target, confirmed=True))
            self.assertEqual(wrapped["error"]["code"], -32602)
            missing = _body(client.call(name, **target))
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["result"]["committed"])
        confirm.assert_not_called()

    def test_direct_wrapper_and_view_retry_counts(self):
        client, _ = self._pair()
        action = "builtin.agent:open_blank_view"
        meta = {"bandscope/request_id": "same"}
        args = {"activate": False}
        wrap = {"tool_id": action, "params": args, "request_id": "same"}
        before = len(self.rt.workspace.list_views())
        self.assertTrue(_body(client.call(action, meta=meta, **args))["ok"])
        self.assertTrue(_body(client.call(action, meta=meta, **args))["ok"])
        self.assertTrue(_body(client.call("run_plugin_action", **wrap))["ok"])
        self.assertEqual(len(self.rt.workspace.list_views()), before + 1)
        conflict = _body(client.call(action, meta=meta, activate=True))
        self.assertEqual(conflict["error_code"], "request_conflict")
        self.assertEqual(len(self.rt.workspace.list_views()), before + 1)
        wrap["request_id"] = "different"
        self.assertTrue(_body(client.call("run_plugin_action", **wrap))["ok"])
        self.assertEqual(len(self.rt.workspace.list_views()), before + 2)
        for rid in ("new-1", "new-1", "new-2"):
            reply = client.call("manage_view", action="new_blank", request_id=rid, activate=False)
            self.assertTrue(_body(reply)["ok"], reply)
        self.assertEqual(len(self.rt.workspace.list_views()), before + 4)

    def test_author_and_user_scope_on_live_catalog_nested_calls_and_cached_retries(self):
        _, pid = self._source()
        allowed = "lab_f:external"
        scopes = {"lab_f:manual": "manual", "lab_f:internal": "internal", allowed: "external"}
        manifest = validate_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": "lab_f", "name": "MCP test",
            "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "contributes": {"agent_tools": [*scopes, "lab_f:new"]},
            "action_access": {"version": 1, "actions": scopes},
        })
        self.assertTrue(manifest.ok, manifest.message)
        client, _ = self._pair()

        def visible():
            return {item["name"] for item in client.send("tools/list")["result"]["tools"]}

        initial = visible()
        plugin = _CountingPlugin()
        self.kernel.activate_plugin_object(plugin, plugin_id="lab_f", version="1.0.0", manifest=manifest.manifest)
        self.assertEqual(visible() - initial, {wire_name(allowed)})
        self.assertTrue(_body(client.call(wire_name(allowed)))["ok"])
        self.assertTrue(_body(client.call(allowed))["ok"])
        self.assertTrue(_body(client.call("run_plugin_action", tool_id=allowed, request_id="wrapped"))["ok"])
        self.assertTrue(_body(client.call("operate_control", control_id="tool:" + allowed, value="{}",
                                          page_id=pid, request_id="control"))["ok"])
        self.assertEqual(plugin.calls, [(allowed, "external")] * 4)
        ui = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        ui.restrict("lab_f", allowed, "internal")
        self.assertEqual(visible(), initial)
        for tool_id in (*scopes, "lab_f:new"):
            for name in (tool_id, wire_name(tool_id)):
                self.assertEqual(client.call(name)["error"]["code"], -32602)
            for method, args in (
                ("describe_plugin_action", dict(tool_id=tool_id)),
                ("run_plugin_action", dict(tool_id=tool_id, request_id="wrapped")),
                ("operate_control", dict(control_id="tool:" + tool_id, page_id=pid, value="{}", request_id="control")),
            ):
                reply = client.call(method, **args)
                self.assertTrue("error" in reply or reply["result"]["isError"], reply)
        self.assertEqual(len(plugin.calls), 4)
        self.assertTrue(self.rt.execute_tool(allowed, {})["ok"])
        self.assertEqual(plugin.calls[-1], (allowed, "internal"))
        self.assertTrue(self.kernel.deactivate_plugin("lab_f"))
        self.assertEqual(visible(), initial)

    def _wait(self, ready):
        deadline = time.monotonic() + 8
        while not ready():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for MCP child")
            time.sleep(0.005)

    def _stdio(self, target):
        # Use the application entry point from an unrelated working directory.
        entry = Path(__file__).resolve().parents[2] / "start.py"
        child = subprocess.Popen(
            [sys.executable, "-B", str(entry), "--agent-mcp", target],
            cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        replies = queue.Queue()

        def receive():
            for line in child.stdout:
                replies.put(line)

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            reader.join(timeout=2)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()

        self.addCleanup(cleanup)

        def exchange(packet):
            child.stdin.write(json.dumps(packet).encode() + b"\n")
            child.stdin.flush()
            if "id" in packet:
                self._wait(lambda: not replies.empty() or child.poll() is not None)
                if replies.empty():
                    self.fail(f"MCP child exited early: {child.stderr.read()!r}")
                reply = json.loads(replies.get_nowait())
                self.assertEqual(reply["id"], packet["id"])
                return reply

        return _Client(exchange), child

    def test_stdio_decline_reconnect_and_revoke_idle_child(self):
        _, pid = self._source()
        target = self.rt.start_mcp()["target"]
        client, proc = self._stdio(target)
        self.assertEqual(client.send("initialize", _initialize())["error"]["code"], -32001)
        self.assertEqual(client.send("tools/list")["error"]["code"], -32002)
        self.rt.confirm_mcp_pair = Mock(return_value=True)
        client.initialize()
        names = {t["name"] for t in client.send("tools/list")["result"]["tools"]}
        self.assertIn("get_workspace", names)
        self.assertNotIn("search_project_files", names)
        self.assertNotIn("edit_project_file", names)
        self.assertIn(wire_name("builtin.agent:inspect_plugin_contracts"), names)
        self.assertEqual(client.call("search_project_files")["error"]["code"], -32602)
        _, second = self._stdio(target)
        self._wait(lambda: second.poll() is not None)
        self.assertEqual(client.send("ping")["result"], {})
        measured = _body(client.call("measure", page_id=pid, operation="stats"))
        self.assertTrue(measured["ok"], measured)
        self.rt.confirm_mcp_image = Mock(side_effect=[False, True])
        denied = _body(client.call("observe_plot", page_id=pid, plane="xy", indices=[0]))
        self.assertEqual(denied["error_code"], "image_declined")
        reply = client.call("observe_plot", page_id=pid, plane="xy", indices=[0])
        self.assertFalse(reply["result"]["isError"], reply)
        image = reply["result"]["content"][1]
        self.assertEqual(image["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(image["data"]).startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(self.rt.confirm_mcp_image.call_count, 2)
        write = dict(action="new_blank", activate=False, request_id="lost-reply")
        before = len(self.rt.workspace.list_views())
        self.assertTrue(_body(client.call("manage_view", **write))["ok"])
        proc.stdin.close()
        self._wait(lambda: proc.poll() is not None and not self.rt.mcp_status()["clients"])
        client, proc = self._stdio(target)
        client.initialize()
        self.assertEqual(self.rt.confirm_mcp_pair.call_count, 2)
        old = _body(client.call("preview", result_id=measured["result_id"], page_id=pid))
        self.assertEqual(old["error_code"], "not_authorized")
        retry = _body(client.call("manage_view", **write))
        self.assertEqual(retry["error_code"], "write_unknown")
        self.assertFalse(retry["retryable"])
        self.assertEqual(len(self.rt.workspace.list_views()), before + 1)
        self.rt.stop_mcp()
        self._wait(lambda: proc.poll() is not None)
        self.assertEqual(proc.returncode, 0)
