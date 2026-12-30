"""Isolated six-pocket analysis across foreground, background, and revoked pages."""
import json
import tempfile
import unittest
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent import operations
from bandscope.builtin.agent.jobs import CancelToken, JobCancelled
from bandscope.builtin.agent.tools import Rejected
from bandscope.contracts.data import DataKind, Map2D
from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
from bandscope.kernel.lifecycle import KernelRuntime


class AgentTargetTests(unittest.TestCase):
    points = [(2, 6), (5, 2), (11, 2), (14, 6), (11, 10), (5, 10)]

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings = self.root / "kernel" / "settings"
        settings.mkdir(parents=True)
        (settings / "builtin.data.json").write_text(json.dumps({"derived_root": str(self.root / "derived")}))
        self.kernel = KernelRuntime(data_root=settings.parent, load_external_plugins=False)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.ws = self.rt.workspace
        host = self.kernel.services.lookup(CORE_WORKSPACE)
        self.admission = self.enterContext(patch.object(host, "_view_admission", return_value=True))
        self.session = self.rt.active_session()
        self.rt.set_export_directory(self.root)
        self.data = np.ones((17, 13, 7, 3), dtype=np.float32)
        for i, (x, y) in enumerate(self.points):
            self.data[x, y, 3] = np.array([11, 101, 1001]) + i
        self.source, self.pid = self.home("six", self.data, frame=1)
        self.rt.toggle_source(self.session.id, self.source, True)

    def home(self, name, sample, *, frame=0):
        path = self.root / (name + ".npz")
        np.savez(path, sample=sample, kx=np.linspace(-1, 1, 17), ky=np.linspace(-1, 1, 13),
                 E=np.arange(7) / 10, time=[-1, 0, 1], axis_mapping_version=1,
                 axis_order=["X", "Y", "E", "T"], E_unit=["eV"], time_unit=["fs"])
        loaded = self.kernel.services.lookup(CORE_DATA).load_source(str(path), activate=True, auto_open=False)
        self.assertTrue(loaded.ok, loaded)
        page = self.ws.create_page("builtin:home", source_id=loaded.source_id, title=name,
                                   params={"frame_index": frame}, open_view=True, activate=True)
        self.assertTrue(page.ok, page)
        return loaded.source_id, page.page_id

    def call(self, name, **args):
        return self.rt.execute_tool(name, args, session_id=self.session.id)

    def success(self, name, **args):
        receipt = self.call(name, **args)
        self.assertTrue(receipt.get("ok"), receipt)
        return receipt

    def test_created_curve_reports_registered_parent_even_when_rendering_is_deferred(self):
        self.admission.return_value = False
        size = len(self.ws.list_pages())
        for open_view in (True, False):
            receipt = self.call(
                "create_result", page_kind="builtin:generic_curve", source_id=self.source,
                parent_page_id=self.pid, request_id=f"lineage-{int(open_view)}",
                open_view=open_view, activate=False,
                params={"base_curve": {"x_axis_key": "E", "x_data": [1, 2], "y_data": [10, 20]}},
            )
            self.assertTrue(receipt["page_registered"], receipt)
            self.assertFalse(receipt["view_opened"])
            self.assertEqual(receipt["ok"], not open_view)
            self.assertEqual(receipt["parent_page_id"], self.pid)
            self.assertEqual(self.ws.get_page(receipt["page_id"]).parent_page_id, self.pid)
        self.assertEqual(len(self.ws.list_pages()), size + 2)
        self.assertEqual(self.ws.active_page().page_id, self.pid)

    def test_six_positions_to_background_map_and_export(self):
        _, other = self.home("unselected", self.data * 5)
        desc = self.success("describe_page", page_id=self.pid)
        target = dict(page_id=self.pid, revision=desc["revision"])
        boxes = [[x-1, x+1, y-1, y+1] for x, y in self.points]
        peaks = self.success("measure", **target, operation="peaks", axis="E", layers=[3],
                             boxes=boxes, grouped=True)
        found = [row["peaks"][0] for row in peaks["measured"]["groups"]]
        self.assertEqual(peaks["committable_artifacts"], [])
        self.assertEqual([p["indices"] for p in found], [dict(X=x, Y=y) for x, y in self.points])
        self.assertEqual([p["value"] for p in found], list(range(101, 107)))
        mapped = self.success("measure", **target, operation="map", axis="E", ranges={"E": [3, 3]})
        self.assertEqual(mapped["committable_artifacts"], ["slice_xy"])
        self.assertEqual(mapped["total"], float(self.data[:, :, 3, 1].sum()))
        self.assertEqual(self.success("preview", result_id=mapped["result_id"])["page_id"], self.pid)
        args = dict(result_id=mapped["result_id"], request_id="k-map", artifact="slice_xy",
                    criterion="six distinct local maxima")
        saved = self.success("commit_result", **args)
        self.assertEqual(saved["source_revision"], desc["revision"])
        self.assertEqual(saved["source_page_id"], self.pid)
        result = saved["result_page_id"]
        self.assertEqual(result, saved["page_id"])
        back = self.success("describe_page", page_id=result)
        self.assertEqual(back["views"], [])
        self.assertEqual(back["revision"], saved["revision"])
        self.assertNotEqual(back["revision"], saved["source_revision"])
        ref = dict(page_id=result, revision=saved["revision"])
        observed = self.success("observe_plot", **ref)
        self.assertTrue(self.rt.take_image(observed["image_id"]).startswith(b"\x89PNG"))
        self.assertEqual(self.success("measure", **ref, operation="stats")["total"], mapped["total"])
        export = dict(page_id=result, fmt="npz", filename="six-map.npz", request_id="export")
        self.assertEqual(self.call("export_map", **export)["error_code"], "confirmation_required")
        self.assertFalse((self.root / export["filename"]).exists())
        self.rt.set_authorization_level("always")
        file = self.success("export_map", **export)
        self.assertEqual(file, self.success("export_map", **export))
        with np.load(file["path"]) as output:
            np.testing.assert_array_equal(output["intensity"], self.data[:, :, 3, 1])
        self.assertEqual(self.ws.active_page().page_id, other)
        self.assertEqual(self.rt._page_views(result), [])

    def test_unbound_page_never_borrows_focus_selections_or_refreshes_it(self):
        bg = self.ws.duplicate_page(self.pid, open_view=False, activate=False)
        self.assertTrue(bg.ok, bg)
        _, other = self.home("private-focus", self.data * 9)
        view = self.ws.active_view()
        add = self.rt.shell.execute_command("builtin.crop_selection:add_selection", view_id=view.view_id)
        self.assertTrue(add.ok and add.result["ok"], add)
        target = dict(page_id=bg.page_id)
        desc = self.success("describe_page", **target)
        self.assertEqual(desc["selection_ids"], [])
        self.assertEqual(desc["views"], [])
        self.assertTrue(desc["snapshot"]["available"])
        edc = self.call("run_selection_edc", **target, request_id="no-selection")
        self.assertEqual(edc["error_code"], "no_selections", edc)
        controls = self.success("inspect_controls", **target)
        self.assertFalse(controls["view_bound"])
        self.assertNotIn("action:refresh", {c["id"] for c in controls["controls"]})
        self.assertEqual(self.success("measure", **target, operation="stats")["total"],
                         float(self.data[..., 1].sum()))
        inspect = self.call("inspect_controls", **target, section="canvas")
        click = dict(**target, control_id="action:refresh", value="click", request_id="refresh")
        refused = self.call("operate_control", **click)
        for receipt in (inspect, refused):
            self.assertEqual(receipt["reason"], "view_required")
            self.assertFalse(receipt["executed"])
            self.assertIn("manage_view", receipt["next_action"])
            self.assertNotIn(other, json.dumps(receipt))
        new = self.success("manage_view", **target, action="open", activate=False, request_id="open")
        self.assertEqual(self.success("operate_control", **click)["view_id"], new["view_id"])
        self.assertEqual(self.ws.active_page().page_id, other)

    def test_nested_widget_retains_task_and_cannot_cross_views(self):
        _, other = self.home("private-focus", self.data * 9)
        view = self.rt._page_views(self.pid)[0]
        active = self.ws.active_view()
        invoke = self.rt.execute_tool
        args = dict(page_id=self.pid, control_id="tool:builtin.crop_selection:list_selections",
                    value="{}", request_id="widget")
        # A widget action reuses the original approval and call identity.
        # Observe the actual contribution, including after a module reload.
        dispatch = import_module(".tool_dispatch", type(self.rt).__module__.rpartition(".")[0])
        run = self.rt._run_contribution
        contexts = []

        def observe(contribution, params):
            contexts.append(dispatch.current_call_context())
            return run(contribution, params)

        with patch.object(self.rt, "execute_tool", wraps=invoke) as recursive, \
                patch.object(self.rt, "_run_contribution", side_effect=observe) as action, \
                patch.object(self.rt, "_record_tool_call", wraps=self.rt._record_tool_call) as record:
            result = invoke("operate_control", args, session_id=self.session.id,
                            caller_id="K", task_id="six", call_id="read")
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["control_id"], args["control_id"])
            record.assert_called_once()
            self.assertTrue(record.call_args.kwargs["record_call"])
            wrong = dict(args, value=json.dumps({"view_id": active.view_id}))
            refused = invoke("operate_control", wrong, session_id=self.session.id)
        self.assertEqual(refused["reason"], "control_target_mismatch")
        self.assertFalse(refused["executed"])
        self.assertNotIn(other, json.dumps(refused))
        recursive.assert_not_called()
        action.assert_called_once()
        contribution, params = action.call_args.args
        self.assertIs(contribution, self.rt._plugin_tools()["builtin.crop_selection:list_selections"])
        context, = contexts
        self.assertEqual((context.session_id, context.caller_id, context.task_id, context.call_id),
                         (self.session.id, "K", "six", "read"))
        self.assertIsNone(dispatch.current_call_context())
        self.assertTrue(params.get("page_id") == self.pid or params.get("view_id") == view.view_id, params)
        self.assertEqual(self.ws.active_page().page_id, other)

    def test_duplicate_refused_a_view_keeps_one_usable_background_page(self):
        self.admission.return_value = False
        count = len(self.ws.list_pages())
        args = dict(page_id=self.pid, request_id="duplicate", value="click", control_id="action:duplicate")
        partial = self.call("operate_control", **args)
        self.assertEqual(partial["code"], "view_limit", partial)
        self.assertTrue(partial["page_registered"] and partial["partial"] and partial["executed"])
        self.assertFalse(partial["view_opened"] or partial["retryable"])
        self.assertEqual(self.pid, partial["source_page_id"])
        self.assertNotEqual(self.pid, partial["page_id"])
        self.assertEqual(self.success("measure", page_id=partial["page_id"], operation="stats")["total"],
                         float(self.data[..., 1].sum()))
        self.admission.return_value = True
        self.assertEqual(partial, self.call("operate_control", **args))
        self.assertEqual(len(self.ws.list_pages()), count + 1)
        self.assertEqual(self.ws.active_page().page_id, self.pid)

    def test_render_model_recovered_only_from_matching_page_and_invalid_rank_fails_closed(self):
        mapped = self.success("measure", operation="map", axis="E", page_id=self.pid)
        saved = self.success("commit_result", result_id=mapped["result_id"], artifact="slice_xy",
                             request_id="map", criterion="check XY")
        result = saved["page_id"]
        snap = self.rt.data.capture_view_data(page_id=result, scope="displayed_current")
        render = Map2D(snap.array, snap.axes[0], snap.axes[1])
        with patch.object(self.rt, "_snapshot_for_page", return_value=(render, None)):
            observed = self.success("observe_plot", page_id=result)
            self.assertTrue(self.rt.take_image(observed["image_id"]).startswith(b"\x89PNG"))
            self.assertEqual(self.success("measure", page_id=result, operation="stats")["total"], mapped["total"])
        malformed = replace(snap, kind=DataKind.CURVE_1D)
        foreign = replace(snap, page_id=self.pid)
        data = Mock(wraps=self.rt.data)
        data.capture_view_data.return_value = foreign
        for candidate, reason in ((malformed, "rank_mismatch"), (foreign, "snapshot_target_mismatch")):
            with patch.object(self.rt, "_snapshot_for_page", return_value=(candidate, None)), \
                    patch.object(self.rt, "data", data):
                denied = self.call("observe_plot", page_id=result)
            self.assertEqual(denied["reason"], reason)
            self.assertFalse(denied["executed"])
            self.assertIn("describe_page", denied["next_action"])
            self.assertNotIn("image_id", denied)

    def test_lost_registration_reply_does_not_repeat_on_new_request_id(self):
        measured = self.success("measure", operation="profile", axis="E", page_id=self.pid)
        args = dict(result_id=measured["result_id"], page_id=self.pid, artifact="slice_dos", criterion="one")
        count = len(self.ws.list_pages())
        create = self.ws.create_page

        def lost(*a, **kw):
            create(*a, **kw)
            raise RuntimeError("reply lost")

        workspace = Mock(wraps=self.ws)
        workspace.create_page.side_effect = lost
        with patch.object(self.rt, "workspace", workspace):
            for rid in ("first", "first", "new"):
                denied = self.call("commit_result", **args, request_id=rid)
                self.assertEqual(denied["error_code"], "write_unknown", denied)
                self.assertFalse(denied["retryable"])
        workspace.create_page.assert_called_once()
        self.assertEqual(len(self.ws.list_pages()), count + 1)

    def test_finished_export_is_read_only_and_does_not_survive_revocation(self):
        measure = self.success("measure", operation="profile", axis="E", page_id=self.pid)
        curve = self.success("commit_result", result_id=measure["result_id"], artifact="slice_dos",
                             request_id="profile", criterion="test historical export")
        self.rt.set_authorization_level("always")
        self.rt.start_conflict_task(self.session.id, "export")
        args = dict(page_id=curve["page_id"], filename="saved.csv", fmt="csv", request_id="saved")

        def export(**changes):
            return self.rt.execute_tool("export_1d", dict(args, **changes), session_id=self.session.id,
                                        task_id="export", record_call=False)

        with patch.object(self.rt, "_do_export", wraps=self.rt._do_export) as handler:
            saved = export()
            self.assertTrue(saved["ok"], saved)
            self.rt.clear_task_artifacts(self.session.id, "export")
            history = export()
            self.assertTrue(history["ok"] and history["reused"], history)
            self.assertFalse(history["executed"])
            self.assertEqual(history["path"], saved["path"])
            rejected = [export(filename="new.csv"), export(request_id="another")]
            self.rt.toggle_source(self.session.id, self.source, False)
            rejected.append(export())
            self.rt.toggle_source(self.session.id, self.source, True)
            rejected.append(export())
            for refusal in rejected:
                self.assertFalse(refusal["ok"] or refusal["executed"])
                self.assertNotIn("path", refusal)
        handler.assert_called_once()
        self.assertFalse((self.root / "new.csv").exists())

    def test_historical_request_neither_rewrites_nor_reports_another_tasks_stored_value(self):
        def write(task, rid, frame):
            return self.rt.execute_tool("operate_control", dict(
                page_id=self.pid, control_id="param:frame_index", value=str(frame), request_id=rid),
                session_id=self.session.id, task_id=task, record_call=False)

        self.rt.start_conflict_task(self.session.id, "old")
        workspace = Mock(wraps=self.ws)
        with patch.object(self.rt, "workspace", workspace):
            first = write("old", "frame", 0)
            self.assertTrue(first["ok"], first)
            self.assertEqual(first["stored"], 0)
            self.assertEqual(write("old", "frame", 0), first)
            self.assertEqual(write("old", "frame", 2)["error_code"], "request_conflict")
            self.rt.clear_task_artifacts(self.session.id, "old")
            self.rt.start_conflict_task(self.session.id, "next")
            second = write("next", "between", 2)
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["stored"], 2)
            previous_task = write("next", "frame", 0)
            self.session.recipient_key = "other-test-recipient"
            previous_recipient = write("next", "between", 2)
        for denied in (previous_task, previous_recipient):
            self.assertEqual(denied["error_code"], "request_conflict")
            self.assertEqual(denied["reason"], "request_scope_changed")
            self.assertFalse(denied["executed"] or denied["retryable"])
            self.assertNotIn("stored", denied)
            self.assertIn("回读", denied["next_action"])
        self.assertEqual(workspace.update_page_params.call_count, 2)
        self.assertEqual(self.ws.get_page(self.pid).provenance["params"]["frame_index"], 2)

    def test_explicit_and_implicit_focus_and_revocation(self):
        private, other = self.home("private-focus", self.data * 9)
        denied = self.call("inspect_controls")
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertEqual(denied["reason"], "implicit_target_not_granted")
        self.assertFalse(denied["executed"])
        self.assertIn("page_id", denied["next_action"])
        for value in (private, other, "private-focus"):
            self.assertNotIn(value, json.dumps(denied))
        controls = self.success("inspect_controls", page_id=self.pid, source_id=self.source)
        self.assertEqual(controls["page_id"], self.pid)
        self.assertEqual(controls["view_id"], self.rt._page_views(self.pid)[0].view_id)
        self.assertTrue(self.rt.set_session_target(self.session.id, self.source, self.pid)["ok"])
        self.assertEqual(self.success("inspect_controls")["page_id"], self.pid)
        self.rt.toggle_source(self.session.id, self.source, False)
        for args in ({}, {"page_id": self.pid}):
            refused = self.call("inspect_controls", **args)
            self.assertEqual(refused["error_code"], "not_authorized")
            self.assertNotIn(self.pid, json.dumps(refused))
        self.rt.toggle_source(self.session.id, self.source, True)
        self.assertEqual(self.success("inspect_controls", page_id=self.pid)["page_id"], self.pid)
        self.assertEqual(self.ws.active_page().page_id, other)

    def test_bad_references_revision_and_repeat_do_not_duplicate(self):
        measured = self.success("measure", operation="profile", axis="E", page_id=self.pid)
        args = dict(result_id=measured["result_id"], request_id="profile", page_id=self.pid,
                    revision=measured["revision"], artifact="slice_dos", criterion="one profile")
        count = len(self.ws.list_pages())
        bad = self.call("commit_result", **dict(args, result_id=self.pid))
        self.assertEqual((bad["error_code"], bad["field"], bad["executed"]), ("not_found", "result_id", False))
        self.assertIn("get_workspace", bad["next_action"])
        with patch.object(self.rt, "_snapshot_for_page", return_value=(None, None)):
            unavailable = self.call("commit_result", **args)
        self.assertFalse(unavailable["ok"] or unavailable["executed"])
        self.assertEqual(unavailable["reason"], "page_snapshot_unavailable")
        self.assertEqual(len(self.ws.list_pages()), count)
        saved = self.success("commit_result", **args)
        self.assertEqual(saved, self.success("commit_result", **args))
        mismatch = dict(args, request_id="wrong-page", page_id=saved["page_id"])
        self.assertEqual(self.call("commit_result", **mismatch)["reason"], "target_changed")
        dup = self.call("commit_result", **dict(args, request_id="second"))
        self.assertEqual(dup["error_code"], "repeated_operation")
        self.assertFalse(dup["executed"])
        self.rt.toggle_source(self.session.id, self.source, False)
        self.assertEqual(self.call("commit_result", **args)["error_code"], "not_authorized")
        self.rt.toggle_source(self.session.id, self.source, True)
        self.assertEqual(saved, self.success("commit_result", **args))
        result = saved["page_id"]
        plot = self.success("observe_plot", page_id=result, revision=saved["revision"])
        self.assertTrue(self.rt.take_image(plot["image_id"]).startswith(b"\x89PNG"))
        self.assertEqual(self.success("measure", page_id=result, operation="stats")["total"],
                         float(self.data[..., 1].sum()))
        self.rt.set_authorization_level("always")
        out = self.success("export_1d", page_id=result, fmt="csv", filename="profile.csv", request_id="export")
        self.assertGreater(Path(out["path"]).stat().st_size, 0)
        self.assertTrue(self.ws.update_page_params(self.pid, {"frame_index": 2}, recompute=True).ok)
        stale = self.call("commit_result", **dict(args, request_id="stale"))
        self.assertEqual(stale["reason"], "revision_changed")
        self.assertIn("measure", stale["next_action"])
        self.assertFalse(stale["executed"])
        self.assertEqual(len(self.ws.list_pages()), count + 1)

    def test_worker_never_registers_after_cancel_regrant_or_page_change(self):
        for op in ("stats", "scan", "scan_peaks"):
            with self.subTest(op=op):
                args = dict(operation=op, page_id=self.pid)
                if op == "scan_peaks":
                    args["regions"] = [{"id": "K", "ranges": {"X": [1, 3], "Y": [5, 7]}}]
                captured = self.rt.prepare_measurement(self.session.id, args)
                prepared = operations.prepare_deferred_measurement(self.rt, self.session, args, captured=captured)
                token = CancelToken()
                token.cancel()
                with self.assertRaises(JobCancelled):
                    operations.compute_deferred_measurement(prepared, cancel_token=token)
                computed = operations.compute_deferred_measurement(prepared)
                self.assertNotIn("result_id", computed)
                self.assertEqual(self.rt._measure_results, {})
                self.rt.toggle_source(self.session.id, self.source, False)
                self.rt.toggle_source(self.session.id, self.source, True)
                with self.assertRaises(Rejected) as denied:
                    operations.register_deferred_measurement(self.rt, self.session, prepared, computed)
                self.assertEqual(denied.exception.code, "not_authorized")
                fresh = operations.prepare_deferred_measurement(self.rt, self.session, args, captured=captured)
                self.assertTrue(self.ws.update_page_params(self.pid, {"probe": op}, recompute=True).ok)
                with self.assertRaises(Rejected) as stale:
                    operations.register_deferred_measurement(self.rt, self.session, fresh, computed)
                self.assertEqual(stale.exception.code, "stale_target")
                self.assertEqual(self.rt._measure_results, {})
