"""4D holdouts: revoke a host operation independently of its delegated provider."""
from __future__ import annotations

import itertools
import json
import tempfile
import threading
import time
import unittest
from contextvars import copy_context
from pathlib import Path

import numpy as np
from PyQt5.QtCore import Qt

from bandscope.builtin.agent.mcp import Protocol, wire_name
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import EXT_CALIBRATION_SOLVERS, EXT_SPECTRAL_ANALYSES
from bandscope.kernel.manifest import require_manifest_payload
from tests.plugins._official_support import boot_runtime, ensure_app, process_events


LAB = "delegation_lab"
MEAN = LAB + ":mean"
OFFSET = LAB + ":offset"
SPECTRAL = "builtin.spectral_analysis"
RUN = SPECTRAL + ".run_external_analysis"
RECOMPUTE = SPECTRAL + ".recompute_external_analysis"
STATUS = SPECTRAL + ".get_analysis_task"
CALIBRATION = "builtin.calibration"
PREVIEW = CALIBRATION + ":preview_calibration"
COMMIT = CALIBRATION + ":request_calibration_commit"
CANCEL = CALIBRATION + ":cancel_calibration"


class _Provider(BandScopePlugin):
    def activate(self, ctx):
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.calls = []
        access = ctx.get_service("kernel.action_access")

        def mean(request):
            self.calls.append((MEAN, access.channel(), request.snapshot.source_id, request.page_id))
            self.started.set()
            if not self.release.wait(8):
                raise TimeoutError("The test did not release the analysis")
            data = np.where(request.selection["mask"], request.snapshot.array, np.nan)
            return {"x": request.snapshot.axes[2].values, "x_axis_key": "E", "x_unit": "eV",
                    "y": np.nanmean(data, axis=(0, 1)) * request.params["scale"], "y_unit": "counts"}

        def offset(request):
            self.calls.append((OFFSET, access.channel(), request["source_id"], request["page_id"]))
            return {"axes": {"E": request["axes"]["E"] + 0.125}, "units": {"E": "eV"},
                    "evidence": {"method": "offset"}}

        schema = ParameterSchema(fields=(
            ParameterFieldSpec(key="scale", label="scale", kind="float", default=3., min_value=1., max_value=5.),
        ))
        ctx.extensions.register(EXT_SPECTRAL_ANALYSES, MEAN, mean, entry="mean", accepts=">=1,<2",
                                metadata={"result_kind": "curve", "requires_selection": True,
                                          "required_data_kinds": ["3d"], "schema": schema})
        ctx.extensions.register(EXT_CALIBRATION_SOLVERS, OFFSET, offset, entry="offset", accepts=">=1,<2")


class _Observer(BandScopePlugin):
    def activate(self, ctx):
        self.workspace = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.shell = ctx.get_service("core.shell")
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.events = []
        for topic in ("data.source_loaded", "builtin.crop_selection.committed", "builtin.calibration.applied"):
            ctx.subscribe(topic, lambda payload, name=topic: self.events.append((name, payload)))


class DelegationHoldoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.kernel, boot = boot_runtime(root)
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.kernel.shutdown)
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        manifest = require_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": LAB, "name": "Delegation lab",
            "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "extensions": {"contributes": [
                {"point": point, "id": key, "version": "1.0", "accepts": ">=1,<2", "entry": key.split(":")[1]}
                for point, key in ((EXT_SPECTRAL_ANALYSES, MEAN), (EXT_CALIBRATION_SOLVERS, OFFSET))
            ]},
            "action_access": {"version": 1, "actions": {MEAN: "external", OFFSET: "external"}},
        }, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.provider = _Provider()
        self.kernel.activate_plugin_object(self.provider, plugin_id=LAB, version="1.0.0", manifest=manifest)
        self.addCleanup(self.provider.release.set)
        self.client = _Observer()
        self.kernel.activate_plugin_object(self.client, plugin_id="holdout_observer", version="1.0.0")
        self.ws = self.client.workspace
        self.admin = self.kernel.active_instance("builtin.shell").context.get_service("kernel.action_access")
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.rt.confirm_mcp_pair = lambda _: True
        self.session = self.rt.active_session()
        self.calibration = self.kernel.active_instance(CALIBRATION).plugin.runtime
        self.confirmations = []
        self.calibration.confirm_calibration = self._approve
        path = root / "sample.npz"
        raw = np.full((4, 3, 7), 2., dtype=np.float32)
        raw[2:] = 11.
        np.savez(path, data=raw, kx=[-2., -1., 1., 2.], ky=[-1., 0., 1.],
                 energy=np.arange(3., -4., -1.), E_unit=["eV"])
        loaded = self.client.shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(loaded.ok and loaded.result.ok, loaded)
        self.sid = loaded.result.source_id
        self.rt.toggle_source(self.session.id, self.sid, True)
        page = self.ws.create_page("builtin:home", source_id=self.sid, open_view=False, activate=False)
        self.assertTrue(page.ok, page)
        self.pid = page.page_id
        self._select(-2., -1.)
        self.client.events.clear()
        self.ids = itertools.count(1)
        self.protocol = self._connect()

    def _select(self, lo, hi):
        update = self.client.crop.commit_selection_update(self.pid, op="add", bounds=[lo, hi, -1., 1., -3., 3.])
        self.assertTrue(update["ok"], update)

    def _connect(self):
        peer = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        reply = peer.receive({"jsonrpc": "2.0", "id": next(self.ids), "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "same", "version": "1"},
        }})
        self.assertIn("result", reply)
        peer.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(peer.session.sources, {self.sid})
        return peer

    def _call(self, channel, tool, **args):
        if channel == "internal":
            response = self.rt.execute_tool(tool, args, session_id=self.session.id)
        else:
            peer = self.protocol if channel == "external" else channel
            reply = peer.receive({"jsonrpc": "2.0", "id": next(self.ids), "method": "tools/call",
                                  "params": {"name": wire_name(tool), "arguments": args}})
            self.assertIn("result", reply)
            response = json.loads(reply["result"]["content"][0]["text"])
        result = response.get("result", response)
        self.assertEqual(response["ok"], result["ok"], response)
        return result

    def _finish(self, channel, task, *, source_revoked=False):
        self.assertEqual(task.get("state"), "running", task)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            process_events(self.app, rounds=1)
            end = self._call(channel, STATUS, task_id=task["task_id"])
            if source_revoked:
                self.assertEqual(end.get("code"), "not_authorized", end)
                self.assertFalse({"task_id", "source_id", "page_id", "source_page_id"} & end.keys())
                # A denied status response alone cannot establish that the worker
                # exited or that the GUI commit was rejected. Observe the terminal
                # receipt separately on the test host, never as the client.
                tasks = self.kernel.active_instance(SPECTRAL).plugin.runtime.analysis_tasks
                if task["task_id"] not in tasks.history:
                    time.sleep(.005)
                    continue
                end = tasks.history[task["task_id"]][-1]
                self.assertEqual(end.get("code"), "not_authorized", end)
            self.assertEqual(end.get("task_id"), task["task_id"], end)
            if end["state"] != "running":
                self.assertEqual((end["source_id"], end["source_page_id"]), (self.sid, self.pid))
                return end
            time.sleep(.005)
        self.fail("No terminal status")

    def _run(self, channel, result_id=None):
        if result_id:
            return self._call(channel, RECOMPUTE, mode="original", result_page_id=result_id,
                              params_override={"scale": 4.})
        return self._call(channel, RUN, analysis_id=MEAN, page_id=self.pid, params={"scale": 3.})

    def _curve(self, pid):
        page = self.ws.get_page(pid)
        self.assertEqual((page.source_id, page.parent_page_id), (self.sid, self.pid))
        data = self.client.data.capture_view_data(page_id=pid, scope="page_raw")
        return (page.provenance.get("params_revision", 0),
                page.provenance["params"]["external_analysis"]["params"]["scale"], data.array.tolist())

    def _interrupt(self, channel, change, *, result_id=None, succeeds=False, source_revoked=False):
        pages = {p.page_id for p in self.ws.list_pages()}
        before = len(self.provider.calls)
        self.provider.started.clear()
        self.provider.release.clear()
        try:
            task = self._run(channel, result_id)
            self.assertTrue(task["ok"], task)
            self.assertTrue(self.provider.started.wait(3))
            self.assertEqual(self.provider.calls[before:], [(MEAN, channel, self.sid, self.pid)])
            change()
        finally:
            self.provider.release.set()
        end = self._finish(channel, task, source_revoked=source_revoked)
        self.assertEqual(len(self.provider.calls), before + 1)
        self.assertEqual(end["ok"], succeeds, end)
        if succeeds:
            self.assertEqual(end["state"], "succeeded")
            self.assertEqual(self._curve(end["page_id"]), (0, 3., [6.] * 7))
            pages.add(end["page_id"])
        else:
            self.assertIn(end["state"], ("failed", "cancelled"))
            self.assertIn(end["code"], ("stale_instance", "not_authorized", "revision_conflict", "cancelled"))
            self.assertNotIn("page_id", end)
        self.assertEqual({p.page_id for p in self.ws.list_pages()}, pages)

    def _revoke_restore(self, owner, action):
        self.admin.restrict(owner, action, "manual")
        self.admin.restrict(owner, action, "external")

    def test_withdraw_only_run_permission_while_algorithm_is_still_authorized(self):
        self._interrupt("external", lambda: self.admin.restrict(SPECTRAL, RUN, "internal"))
        self.assertNotIn(RUN, self.protocol.session.available())
        self.assertEqual(self.admin.describe(LAB)[MEAN]["scope"], "external")
        # An unrelated denial or an external-only cut must not kill an internal job.
        self._interrupt("internal", lambda: self.admin.restrict(LAB, OFFSET, "manual"), succeeds=True)

    def test_regrant_does_not_revive_inflight_run_or_algorithm(self):
        for owner, action in ((SPECTRAL, RUN), (LAB, MEAN)):
            with self.subTest(action=action):
                self._interrupt("external", lambda: self._revoke_restore(owner, action))
        self._interrupt("external", lambda: None, succeeds=True)

    def test_withdrawal_after_worker_return_before_queued_gui_delivery(self):
        # Observe the real worker's completion signal without pumping the GUI.
        # All business operations still go through the paired connection.
        finished = threading.Event()
        task_ids = []

        def observe(task_id, context):
            task_ids.append(task_id)
            finished.set()

        tasks = self.kernel.active_instance(SPECTRAL).plugin.runtime.analysis_tasks
        tasks.finished.connect(observe, Qt.DirectConnection)
        try:
            def change():
                self.provider.release.set()
                self.assertTrue(finished.wait(3))
                self._revoke_restore(SPECTRAL, RUN)

            self._interrupt("external", change)
            self.assertEqual(len(task_ids), 1)
        finally:
            tasks.finished.disconnect(observe)

    def test_recompute_cannot_replace_curve_after_its_own_entry_was_withdrawn(self):
        for channel in ("internal", "external"):
            with self.subTest(channel=channel):
                first = self._finish(channel, self._run(channel))
                pid = first["page_id"]
                baseline = self._curve(pid)
                self.assertEqual(baseline, (0, 3., [6.] * 7))
                self._interrupt(channel, lambda: self.admin.restrict(SPECTRAL, RECOMPUTE, "manual"),
                                result_id=pid)
                self.assertEqual(self._curve(pid), baseline)
                self.admin.restrict(SPECTRAL, RECOMPUTE, "external")
                self._interrupt(channel, lambda: self._revoke_restore(LAB, MEAN), result_id=pid)
                self.assertEqual(self._curve(pid), baseline)
                fresh = self._finish(channel, self._run(channel, pid))
                self.assertEqual(fresh["page_id"], pid)
                self.assertEqual(self._curve(pid), (1, 4., [8.] * 7))

    def test_inflight_selection_change_invalidates_snapshot(self):
        self._interrupt("external", lambda: self._select(1., 2.))

    def test_reselecting_source_cannot_reauthorize_an_inflight_analysis(self):
        def reselect():
            self.rt.toggle_source(self.session.id, self.sid, False)
            self.rt.toggle_source(self.session.id, self.sid, True)

        self._interrupt("internal", reselect, source_revoked=True)
        self._interrupt("internal", lambda: None, succeeds=True)

    def _approve(self, preview):
        self.confirmations.append(preview["source_id"])
        return True

    def _axes(self):
        data = self.client.data.capture_view_data(page_id=self.pid, scope="source_raw",
                                                 include_source_transforms=False)
        self.assertEqual(data.source_id, self.sid)
        box = self.client.crop.get_selection_snapshot(self.pid)
        return (data.data_generation, {a.role: a.values.tolist() for a in data.axes},
                box["revision"], list(box["bounds"]), data.array.tobytes())

    def _candidate(self):
        target = {"page_id": self.pid, "source_id": self.sid}
        old = len(self.provider.calls)
        before = self._axes()
        preview = self._call("external", PREVIEW, solver_id=OFFSET, **target)
        self.assertTrue(preview["ok"], preview)
        self.assertFalse(preview["committed"])
        self.assertEqual(self._axes(), before)
        self.assertEqual(self.provider.calls[old:], [(OFFSET, "external", self.sid, self.pid)])
        return dict(target, candidate_id=preview["candidate_id"])

    def _reject(self, channel, args, *, action=COMMIT):
        state, events, calls = self._axes(), list(self.client.events), list(self.provider.calls)
        response = self._call(channel, action, **args)
        self.assertFalse(response["ok"], response)
        self.assertFalse(response.get("committed"))
        self.assertEqual(self._axes(), state)
        self.assertEqual(self.client.events, events)
        self.assertEqual(self.provider.calls, calls)

    def test_second_connection_with_same_name_and_source_cannot_cancel_or_commit(self):
        candidate = self._candidate()
        second = self._connect()
        self.assertNotEqual(second.session.connection_id, self.protocol.session.connection_id)
        for action in (COMMIT, CANCEL):
            self._reject(second, candidate, action=action)
        self.assertFalse(self.confirmations)
        before = self._axes()
        result = self._call("external", COMMIT, **candidate)
        self.assertTrue(result["committed"], result)
        after = self._axes()
        self.assertEqual(after[0], result["data_generation"])
        self.assertGreater(after[0], before[0])
        np.testing.assert_allclose(after[1]["E"], np.array(before[1]["E"]) + .125)
        self.assertEqual(after[2], before[2] + 1)
        self.assertEqual(after[-1], before[-1])
        self.assertEqual(self.confirmations, [self.sid])
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len([e for e in self.client.events if e[0] == "builtin.calibration.applied"]), 1)

    def test_regrant_does_not_restore_an_old_calibration_preview(self):
        for owner, action in ((LAB, OFFSET), (CALIBRATION, PREVIEW)):
            with self.subTest(action=action):
                candidate = self._candidate()
                self._revoke_restore(owner, action)
                self._reject("external", candidate)
        self.assertFalse(self.confirmations)

    def test_solver_or_commit_restricted_while_confirmation_is_open(self):
        for owner, action in ((LAB, OFFSET), (CALIBRATION, COMMIT)):
            with self.subTest(action=action):
                candidate = self._candidate()
                # Simulate an independent local UI event during the confirmation.
                local = copy_context()

                def confirm(preview):
                    local.run(lambda: self.admin.restrict(owner, action, "manual"))
                    return self._approve(preview)

                self.calibration.confirm_calibration = confirm
                self._reject("external", candidate)
                self.admin.restrict(owner, action, "external")
                self._reject("external", candidate)
        self.assertEqual(self.confirmations, [self.sid, self.sid])

    def test_selection_changed_after_preview_requires_a_fresh_candidate(self):
        candidate = self._candidate()
        self._select(1., 2.)
        self._reject("external", candidate)
        self.assertFalse(self.confirmations)
