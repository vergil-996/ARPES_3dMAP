"""4D: one selected spectrum, four callers, and the authority behind a cached write."""
from __future__ import annotations

import itertools
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

import numpy as np
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QAction, QApplication, QDialogButtonBox, QLineEdit

from bandscope.builtin.agent.mcp import Protocol
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_SPECTRAL_ANALYSES, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import validate_manifest_payload


COMMAND = "builtin.spectral_analysis:"
TOOL = "builtin.spectral_analysis."
DISCOVER = "discover_external_analyses"
RUN = "run_external_analysis"
RECOMPUTE = "recompute_external_analysis"
STATUS = "get_analysis_task"
CANCEL = "cancel_analysis_task"
ALGORITHM = "lab_f_window:mean"
LOCAL_ONLY = "lab_f_window:local"
ENERGY = np.arange(-6, 1, dtype=float)
BOUNDS = [-3, -1, -2, 2, -6, 0]


class _Author(BandScopePlugin):
    """Keep the numerical implementation identical for the two declared scopes."""

    def activate(self, ctx):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        access = ctx.get_service("kernel.action_access")

        def mean(request):
            snap = request.snapshot
            self.calls.append((request.analysis_id, access.channel(), request.page_id, snap.source_id,
                               request.params["scale"], threading.get_ident()))
            self.started.set()
            if not self.release.wait(timeout=5):
                raise TimeoutError("test did not release the worker")
            intensity = np.where(request.selection["mask"], snap.array, np.nan)
            return {"x": snap.axes[2].values, "x_unit": snap.axes[2].unit, "x_label": "Energy",
                    "x_axis_key": "E", "y": np.nanmean(intensity, axis=(0, 1)) * request.params["scale"],
                    "y_unit": "counts", "y_label": "Mean"}

        for key in (ALGORITHM, LOCAL_ONLY):
            ctx.extensions.register(
                EXT_SPECTRAL_ANALYSES, key, mean, entry=key.split(":")[1], accepts=">=1,<2",
                display_name=key, metadata={
                    "result_kind": "curve", "requires_selection": True,
                    "required_data_kinds": ["3d"], "required_axes": ["x", "e"],
                    "schema": ParameterSchema(fields=(
                        ParameterFieldSpec(key="scale", label="Scale", kind="float", min_value=0.1,
                                           max_value=100.0, default=1.0),
                    )),
                },
            )


class _Consumer(BandScopePlugin):
    def activate(self, ctx):
        self.shell = ctx.get_service("core.shell")
        self.data = ctx.get_service("core.data")
        self.workspace = ctx.get_service("core.workspace")
        self.crop = ctx.get_service("builtin.crop_selection.service")


class SpectralCrossEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "settings").mkdir()
        (root / "settings/builtin.data.json").write_text(json.dumps({"derived_root": str(root / "derived")}))
        self.kernel = KernelRuntime(data_root=root, load_external_plugins=False)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        declared = validate_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": "lab_f_window", "name": "Window",
            "version": "1.2.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "extensions": {"contributes": [
                {"point": EXT_SPECTRAL_ANALYSES, "accepts": ">=1,<2", "version": "1.0",
                 "id": key, "entry": key.split(":")[1]} for key in (ALGORITHM, LOCAL_ONLY)
            ]},
            "action_access": {"version": 1, "actions": {ALGORITHM: "external", LOCAL_ONLY: "manual"}},
        })
        self.assertTrue(declared.ok, declared.message)
        self.author = _Author()
        self.kernel.activate_plugin_object(self.author, plugin_id="lab_f_window", version="1.2.0",
                                           manifest=declared.manifest)
        self.addCleanup(self.author.release.set)
        self.consumer = _Consumer()
        self.kernel.activate_plugin_object(self.consumer, plugin_id="lab_f_consumer", version="1.0.0")
        self.ws = self.consumer.workspace
        path = root / "two-windows.npz"
        raw = np.full((6, 5, 7), 2.0, dtype=np.float32)
        raw[3:] = 5.0
        np.savez(path, data=raw, kx=[-3., -2., -1., 1., 2., 3.], ky=np.arange(-2., 3.),
                 energy=ENERGY, E_unit=["eV"])
        loaded = self.consumer.shell.execute_command("builtin.data.load_source", path=str(path),
                                                     activate=True, auto_open=False)
        self.assertTrue(loaded.ok and loaded.result.ok, loaded)
        self.sid = loaded.result.source_id
        self.home = self.ws.create_page("builtin:home", source_id=self.sid, open_view=True, activate=True)
        self.assertTrue(self.home.ok, self.home)
        self.pid = self.home.page_id
        selection = self.consumer.crop.commit_selection_update(self.pid, op="add", bounds=BOUNDS)
        self.assertTrue(selection["ok"], selection)
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.session = self.agent.active_session()
        self.agent.toggle_source(self.session.id, self.sid, True)
        self.agent.set_authorization_level("auto")
        self.approvals = []

        def approve(text):
            self.approvals.append(text)
            return True

        self.agent.confirm_mcp_pair = approve
        self.seq = itertools.count(1)
        self._pair()
        self.run_args = dict(analysis_id=ALGORITHM, page_id=self.pid, params={"scale": 3.0})

    def _pair(self):
        self.protocol = Protocol(self.agent._approve_mcp_client, self.agent._report_mcp_tool)
        reply = self.protocol.receive({
            "jsonrpc": "2.0", "id": next(self.seq), "method": "initialize",
            "params": {"clientInfo": {"name": "F-cross-entry", "version": "1"},
                       "protocolVersion": "2025-11-25", "capabilities": {}},
        })
        self.assertIn("result", reply)
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listing = self.protocol.receive({"jsonrpc": "2.0", "id": next(self.seq), "method": "tools/list"})
        names = {t["name"] for t in listing["result"]["tools"]}
        self.assertTrue({TOOL + operation for operation in (RUN, RECOMPUTE, DISCOVER, STATUS, CANCEL)} <= names)

    def _mcp(self, name, args, request_id=None):
        params = {"name": name, "arguments": args}
        if request_id:
            params["_meta"] = {"bandscope/request_id": request_id}
        response = self.protocol.receive({"jsonrpc": "2.0", "id": next(self.seq),
                                          "method": "tools/call", "params": params})
        self.assertIn("result", response, response)
        result = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(response["result"]["isError"], not result["ok"])
        return result

    def _call(self, route, operation, args, request_id=None):
        if route == "plugin":
            outer = self.consumer.shell.execute_command(COMMAND + operation, **args)
            self.assertTrue(outer.ok, outer)
            return outer.result
        name = TOOL + operation
        if route == "internal":
            outer = self.agent.execute_tool(name, args, session_id=self.session.id)
        elif route == "external":
            outer = self._mcp(name, args, request_id)
        else:
            raise AssertionError(route)
        inner = outer.get("result")
        if inner is not None:
            self.assertEqual(outer["ok"], inner["ok"], outer)
            return inner
        self.assertFalse(outer["ok"], outer)
        return outer

    def _wait(self, poll):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.app.processEvents()
            result = poll()
            if result:
                return result
            time.sleep(0.005)
        self.fail("Timed out waiting for the spectral operation")

    def _finish(self, route, submitted):
        self.assertTrue(submitted["ok"], submitted)
        self.assertEqual(submitted["state"], "running", submitted)
        self.assertNotIn("page_id", submitted)
        task = submitted["task_id"]

        def poll():
            result = self._call(route, STATUS, {"task_id": task})
            self.assertEqual(result.get("task_id"), task, result)
            return result if result.get("state") in ("succeeded", "failed", "cancelled") else None

        return self._wait(poll)

    def _success(self, route, submitted):
        finished = self._finish(route, submitted)
        self.assertTrue(finished["ok"], finished)
        self.assertEqual(finished["state"], "succeeded")
        self.assertEqual(finished["source_page_id"], self.pid)
        return finished["page_id"]

    def _menu(self, accept):
        canvas = self.kernel.active_instance("builtin.canvas").context
        spectral = self.kernel.active_instance("builtin.spectral_analysis").context
        slot, = [item for item in canvas.contributions(EXT_UI_SLOTS)
                 if item.item_id == COMMAND + "external_analyses"]
        hit = {"page_id": self.pid, "view_id": self.home.view_id}
        canvas.publish("builtin.canvas.context_menu_requested", hit)
        clicked = []

        def answer():
            dialog = self.app.activeModalWidget()
            if dialog is None:
                return
            field = dialog.findChild(QLineEdit, "scale")
            buttons = dialog.findChild(QDialogButtonBox)
            if field is None or buttons is None:
                dialog.reject()
                return
            field.setText("3")
            clicked.append(accept)
            buttons.button(QDialogButtonBox.Ok if accept else QDialogButtonBox.Cancel).click()
            if dialog.isVisible():
                dialog.reject()

        try:
            menu = slot.action_factory(spectral)
            self.assertIsInstance(menu, QAction)
            action, = [a for a in menu.menu().actions() if a.property("analysis_id") == ALGORITHM]
            self.assertTrue(action.isEnabled())
            QTimer.singleShot(0, answer)
            action.trigger()
        finally:
            canvas.publish("builtin.canvas.context_menu_closed", hit)
        self.assertEqual(clicked, [accept])

    def _pages(self):
        return {p.page_id for p in self.ws.list_pages()}

    def _check_curve(self, pid, analysis_id=ALGORITHM):
        page = self.ws.get_page(pid)
        self.assertEqual((page.parent_page_id, page.source_id), (self.pid, self.sid))
        values = self.consumer.data.capture_view_data(page_id=pid, scope="page_raw")
        self.assertEqual((values.page_id, values.source_id), (pid, self.sid))
        np.testing.assert_array_equal(values.array, [6] * 7)
        np.testing.assert_array_equal(values.axes[0].values, ENERGY)
        self.assertEqual([a.unit for a in values.axes], ["eV", "counts"])
        record = page.provenance["params"]["external_analysis"]
        self.assertEqual(record["source_page_id"], self.pid)
        self.assertEqual(record["analysis_id"], analysis_id)
        self.assertEqual(record["provider_plugin_id"], "lab_f_window")
        self.assertEqual(record["provider_version"], "1.2.0")
        self.assertEqual(record["params"], {"scale": 3.0})
        self.assertEqual(list(record["selection"]["bounds"]), BOUNDS)
        self.assertTrue(record["input_digest"])
        return record

    def test_one_selected_spectrum_from_menu_plugin_agent_and_mcp(self):
        before = self._pages()
        self._menu(False)
        self.assertEqual(self.author.calls, [])
        self.assertEqual(self._pages(), before)
        self._menu(True)
        menu_pid, = self._wait(lambda: self._pages() - before)
        reference = self._check_curve(menu_pid)
        for route in ("plugin", "internal", "external"):
            with self.subTest(route=route):
                initial = self._pages()
                listing = self._call(route, DISCOVER, {"page_id": self.pid})
                visible = {item["analysis_id"] for item in listing["analyses"] if item["available"]}
                self.assertIn(ALGORITHM, visible)
                self.assertEqual(LOCAL_ONLY in visible, route == "plugin")
                request = self._call(route, RUN, dict(self.run_args, activate=False, open_view=False))
                pid = self._success(route, request)
                self.assertEqual(self._pages() - initial, {pid})
                self.assertEqual(self._check_curve(pid), reference)
                if route == "external":
                    described = self._mcp("describe_page", {"page_id": pid})
                    self.assertTrue(described["ok"], described)
                    self.assertEqual(described["page"]["provenance"]["params"]["base_curve"]["y_data"], [6] * 7)
        self.assertEqual(len(self.approvals), 1)
        self.assertEqual([row[:5] for row in self.author.calls],
                         [(ALGORITHM, channel, self.pid, self.sid, 3.0)
                          for channel in ("manual", "manual", "internal", "external")])
        self.assertTrue(all(row[5] != threading.get_ident() for row in self.author.calls))

    def _restrict_algorithm(self):
        settings = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        settings.restrict("lab_f_window", ALGORITHM, "manual")

    def _deny_routes(self, args, result_pid):
        before, calls = self._pages(), list(self.author.calls)
        revision = self.ws.get_page(result_pid).provenance.get("params_revision", 0)
        for route in ("external", "internal"):
            for op, payload in (
                (RUN, args),
                (RECOMPUTE, {"result_page_id": result_pid, "mode": "original"}),
                (RECOMPUTE, {"result_page_id": result_pid, "mode": "current"}),
            ):
                with self.subTest(route=route, action=op, args=payload):
                    reply = self._call(route, op, payload)
                    self.assertFalse(reply["ok"], reply)
                    self.assertNotIn("task_id", reply)
        for method, payload in (
            ("run_plugin_action", dict(tool_id=TOOL + RUN, params=args, request_id="denied-wrap")),
            ("operate_control", dict(control_id="tool:" + TOOL + RUN, value=json.dumps(args),
                                     page_id=self.pid, request_id="denied-control")),
        ):
            with self.subTest(method=method):
                blocked = self._mcp(method, payload)
                self.assertFalse(blocked["ok"], blocked)
                self.assertNotIn("task_id", blocked.get("result", {}))
        self.app.processEvents()
        self.assertEqual(self.author.calls, calls)
        self.assertEqual(self._pages(), before)
        self.assertEqual(self.ws.get_page(result_pid).provenance.get("params_revision", 0), revision)

    def test_manual_algorithm_cannot_be_run_or_recomputed_through_ai(self):
        args = dict(self.run_args, analysis_id=LOCAL_ONLY)
        result_pid = self._success("plugin", self._call("plugin", RUN, args))
        self._check_curve(result_pid, LOCAL_ONLY)
        self._deny_routes(args, result_pid)
        self.assertEqual(len(self.author.calls), 1)

    def test_restriction_blocks_nested_and_cached_requests_even_if_command_stays_visible(self):
        args = dict(self.run_args, activate=False, open_view=False)
        initial = self._call("external", RUN, args, request_id="original")
        result_pid = self._success("external", initial)
        replay = dict(tool_id=TOOL + RUN, request_id="original", params=args)
        repeated = self._mcp("run_plugin_action", replay)
        self.assertEqual(repeated["result"]["task_id"], initial["task_id"])
        self.assertEqual(len(self.author.calls), 1)
        update = dict(result_page_id=result_pid, mode="original", params_override={"scale": 3.0})
        recomputed = self._call("external", RECOMPUTE, update, request_id="refresh")
        self.assertEqual(self._success("external", recomputed), result_pid)
        self.assertEqual(len(self.author.calls), 2)
        self._check_curve(result_pid)
        control = dict(control_id="tool:" + TOOL + RUN, value=json.dumps(args),
                       page_id=self.pid, request_id="from-control")
        controlled = self._mcp("operate_control", control)
        self.assertTrue(controlled["ok"], controlled)
        self._check_curve(self._success("external", controlled["result"]))
        self.assertEqual(len(self.author.calls), 3)
        self._restrict_algorithm()
        self.assertTrue(self.protocol.session.active)
        listing = self._call("external", DISCOVER, {"page_id": self.pid})
        self.assertNotIn(ALGORITHM, {item["analysis_id"] for item in listing["analyses"]})
        self._deny_routes(args, result_pid)
        before = self._pages()
        for name, payload, rid in (
            (TOOL + RUN, args, "original"),
            ("run_plugin_action", replay, None),
            (TOOL + RECOMPUTE, update, "refresh"),
            ("operate_control", control, None),
        ):
            with self.subTest(cached=name):
                denied = self._mcp(name, payload, rid)
                self.assertFalse(denied["ok"], denied)
                self.assertEqual(denied["error_code"], "write_unknown", denied)
                self.assertFalse(denied["retryable"])
                self.assertNotIn("task_id", denied.get("result", {}))
        self.assertEqual(len(self.author.calls), 3)
        self.assertEqual(self._pages(), before)

    def test_local_confirmation_and_parameter_checks_precede_background_dispatch(self):
        before = self._pages()
        self.agent.set_authorization_level("ask")
        self._pair()
        decisions = []
        for decision in (None, False, True):
            def confirm(prompt):
                decisions.append((prompt["tool"], decision))
                return decision

            self.agent.confirm_callback = confirm
            response = self._call("external", RUN, self.run_args, request_id="confirm")
            if decision is not True:
                self.assertEqual(response["error_code"], "confirmation_required", response)
                self.assertEqual(self._pages(), before)
                self.assertFalse(self.author.calls)
        self.assertEqual(decisions, [(TOOL + RUN, choice) for choice in (None, False, True)])
        result_pid = self._success("external", response)
        self._check_curve(result_pid)
        for route in ("plugin", "internal", "external"):
            for method, args in ((RUN, dict(self.run_args, params={"scale": 200})),
                                 (RECOMPUTE, dict(result_page_id=result_pid, params_override={"scale": 200}))):
                rejected = self._call(route, method, args)
                self.assertFalse(rejected["ok"], rejected)
                self.assertEqual(rejected["code"], "invalid_params")
                self.assertNotIn("task_id", rejected)
        self.assertEqual(len(self.author.calls), 1)
        self.assertEqual(self._pages() - before, {result_pid})
        self._check_curve(result_pid)

    def test_inflight_algorithm_restriction_prevents_late_commit(self):
        before = self._pages()
        self.author.release.clear()
        initial = self._call("external", RUN, self.run_args, request_id="inflight")
        self._wait(self.author.started.is_set)
        task = {"task_id": initial["task_id"]}
        for route in ("plugin", "internal"):
            for operation in (STATUS, CANCEL):
                self.assertFalse(self._call(route, operation, task)["ok"])
        self.assertEqual(self._call("external", STATUS, task)["state"], "running")
        self._restrict_algorithm()
        self.author.release.set()
        terminal = self._finish("external", initial)
        self.assertFalse(terminal["ok"], terminal)
        self.assertIn(terminal["state"], ("failed", "cancelled"))
        self.assertNotIn("page_id", terminal)
        self.assertEqual(self._pages(), before)
        self.assertEqual(len(self.author.calls), 1)

    def test_only_original_connection_can_cancel_its_task(self):
        before = self._pages()
        self.author.release.clear()
        initial = self._call("external", RUN, self.run_args, request_id="pending")
        self._wait(self.author.started.is_set)
        task = {"task_id": initial["task_id"]}
        owner = self.protocol
        self._pair()
        self.assertFalse(self._call("external", STATUS, task)["ok"])
        self.assertFalse(self._call("external", CANCEL, task)["ok"])
        self.protocol = owner
        cancelled = self._call("external", CANCEL, task)
        self.assertEqual(cancelled["state"], "cancelled", cancelled)
        self.author.release.set()
        self.assertEqual(self._finish("external", initial)["state"], "cancelled")
        self.assertEqual(self._pages(), before)
        self.assertEqual(len(self.author.calls), 1)
