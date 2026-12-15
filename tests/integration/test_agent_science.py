import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.deepseek import Settings, Turn
from bandscope.agent.mcp import Protocol
from bandscope.agent.tools import Rejected
from bandscope.app import agent_analysis
from bandscope.app.agent_jobs import CancelToken, JobRunner
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from tests.support.agent_science import pair
from tests.support.view_recipe import control_window


def wait_until(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class AgentScience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.item = pair(1031)[0]
        self.load("private.npz")
        self.ws = self.window.left_workspace
        self.target = dict(source_id=self.window.source_manager.active_id, page_id=self.ws.current_page_id)
        self.memory = TaskMemory()
        self.approval = Mock(return_value=True)
        self.confirm = Mock(return_value=True)
        self.session = self.grant()
        self.page = self.call("describe_page", self.target)
        self.args = dict(self.target, revision=self.page["revision"])
        self.scan = dict(operation="scan", boxes=[self.item.box], ranges={"E": self.item.window})

    def load(self, name, **options):
        path = self.root / name
        self.item.save(path, **options)
        self.assertTrue(self.window.load_data(str(path)))
        self.window.core.source_identity.future.result(timeout=20)

    def grant(self, mode="always"):
        return AgentSession(self.window, [self.target["source_id"]], self.root, mode=mode,
                            approve_image=self.approval, confirm=self.confirm, memory=self.memory)

    def call(self, name, args):
        data = self.session.call(name, args)
        self.assertTrue(data["ok"], data)
        self.assertNotIn("private", json.dumps(data, allow_nan=False))
        return data

    def temp(self, **options):
        result = self.call("measure", self.args | options)
        return dict(self.args, result_id=result["result_id"])

    def commit(self, ref, artifact="slice_dos"):
        return dict(ref, artifact=artifact, request_id="publish", criterion="已给参考及实际采样范围")

    def test_scan_union_ignores_existing_selection_and_exports_registered_curve(self):
        boxes = self.window.selection_controller.page_selections
        boxes.add(self.args["page_id"], CropSelection("3d", ("X", "Y", "E"), (-.1, .1, -.2, .2, -1., 1.)))
        self.args["revision"] = self.call("describe_page", self.target)["revision"]
        before = self.call("get_workspace", {})
        ref = self.temp(**self.scan)
        self.assertEqual(self.call("get_workspace", {}), before)
        preview = self.call("preview", dict(ref, image=True))
        self.approval.assert_not_called()
        self.assertTrue(self.session.take_image(preview["image_id"]).startswith(b"\x89PNG"))
        self.assertEqual([v["total"] for v in preview["measured"]["checks"]], self.item.reference()[::2].tolist())
        receipt = self.call("commit_result", self.commit(ref))
        self.assertEqual(receipt, self.call("commit_result", self.commit(ref)))
        retried = self.temp(**self.scan)
        self.call("preview", retried)
        duplicate = self.session.call("commit_result", dict(self.commit(retried), request_id="duplicate"))
        self.assertEqual(duplicate["error_code"], "repeated_operation")
        self.confirm.assert_not_called()
        self.assertEqual(receipt["kind"], "slice_dos")
        page = dict(self.target, page_id=receipt["page_id"])
        info = self.call("describe_page", page)
        spec = self.ws.page_by_id(page["page_id"])
        context = self.window._compute_render_context(spec)
        np.testing.assert_array_equal(context["y_data"], self.item.reference())
        np.testing.assert_array_equal(context["x_data"], self.item.coords["delay"])
        self.assertEqual(info["measured"]["boxes"], [tuple(self.item.box)])
        self.assertEqual(self.ws.current_page_id, self.args["page_id"])
        self.assertEqual(len(boxes.entries_for_page(self.args["page_id"])), 1)
        export = dict(page, revision=info["revision"], filename="scan.csv", fmt="csv", kind="data", request_id="csv")
        self.call("export_1d", export)
        self.call("export_1d", export)
        self.assertEqual(len(list(self.root.glob("*.csv"))), 1)
        self.session.revoke(end_turn=True)
        self.assertFalse(self.session.results)
        np.testing.assert_array_equal(self.window._compute_render_context(spec)["y_data"], self.item.reference())
        self.assertEqual(len(self.memory.verify(self.window.source_manager, self.root)), 2)

    def test_slice_readback_uses_explicit_layer_and_frame(self):
        before = self.ws.current_page_id
        edge = self.item.edge
        ref = self.temp(operation="map", ranges={"E": [edge, edge]})
        preview = self.call("preview", dict(ref, image=True))
        self.assertEqual(preview["panels"][0]["indices"], (edge, edge))
        receipt = self.call("commit_result", self.commit(ref, "slice_xy"))
        self.assertTrue(receipt["verified"])
        self.assertEqual(self.ws.current_page_id, before)
        spec = self.ws.page_by_id(receipt["page_id"])
        context = self.window._compute_render_context(spec)
        self.assertEqual(context["slice_info"]["range"], (edge, edge))
        np.testing.assert_array_equal(context["data"], self.item.data[:, :, edge, 0])
        target = dict(self.target, page_id=spec.page_id)
        page = self.call("describe_page", target)
        result = self.call("measure", dict(target, revision=page["revision"], operation="scan",
                                           boxes=[self.item.box]))
        expected = self.item.reference(window=[edge, edge])
        self.assertEqual(result["measured"]["checks"][0]["total"], expected[0])

    def test_any_full_plane_can_be_committed_only_in_its_original_orientation(self):
        for normal, (axis, artifact) in enumerate(zip("XYE", ("slice_yz", "slice_xz", "slice_xy"))):
            with self.subTest(axis=axis):
                ref = self.temp(operation="map", axis=axis, ranges={axis: [4, 7]})
                self.call("preview", ref)
                wrong = "slice_xz" if axis != "Y" else "slice_yz"
                request = dict(self.commit(ref, wrong), request_id=artifact)
                self.assertEqual(self.session.call("commit_result", request)["field"], "artifact")
                receipt = self.call("commit_result", dict(request, artifact=artifact))
                spec = self.ws.page_by_id(receipt["page_id"])
                context = self.window._compute_render_context(spec)
                self.assertEqual(context["slice_info"]["axis"], normal)
                self.assertEqual(tuple(context["slice_info"]["range"]), (4, 7))
                expected = np.take(self.item.data[..., 0], np.arange(4, 8), axis=normal).sum(axis=normal)
                np.testing.assert_array_equal(context["data"], expected)
        self.confirm.assert_not_called()

    def test_expiry_decline_and_revision_change_do_not_publish(self):
        self.session = self.grant("ask")
        before = self.call("get_workspace", {})
        ref = self.temp(**self.scan)
        self.call("preview", ref)
        self.confirm.return_value = False
        self.assertEqual(self.session.call("commit_result", self.commit(ref))["error_code"], "declined")
        self.confirm.return_value = True
        self.session.results[ref["result_id"]].expires = 0
        self.assertEqual(self.session.call("commit_result", self.commit(ref))["error_code"], "result_expired")
        ref = self.temp(**self.scan)
        self.call("preview", ref)
        self.confirm.side_effect = lambda *_: self.window.core.coords["X"].__setitem__(0, -3) or True
        self.assertEqual(self.session.call("commit_result", self.commit(ref))["reason"], "axes_changed")
        self.confirm.side_effect = None
        self.confirm.return_value = True
        self.assertEqual(self.call("get_workspace", {}), before)

    def test_preview_with_image_asks_once_and_local_preview_keeps_its_own_permission(self):
        self.session = self.grant("ask")
        self.session.show_preview = Mock()
        ref = self.temp(**self.scan)
        self.confirm.reset_mock()
        preview = self.call("preview", dict(ref, image=True))
        self.confirm.assert_not_called()
        self.approval.assert_called_once()
        png, details = self.approval.call_args.args
        self.assertEqual(details["tool"], "preview")
        self.assertEqual(self.session.take_image(preview["image_id"]), png)
        self.assertIsNone(self.session.show_preview.call_args.args[0])  # Already on the approval card.
        self.call("preview", ref)
        self.confirm.assert_called_once_with("preview", ref)
        self.assertEqual(self.session.show_preview.call_args.args[0], png)
        self.approval.assert_called_once()

    def test_preview_recheck_keeps_projected_layers_until_result_expires(self):
        self.session = self.grant("auto")
        ref = self.temp(operation="map", boxes=[self.item.box], ranges={"E": self.item.window})
        preview = self.call("preview", dict(ref, image=True))
        self.session.take_image(preview["image_id"])
        point = dict(self.args, image_id=preview["image_id"], region=[.2, .25, .8, .75], zoom=True)
        zoom = self.call("observe_plot", point)
        self.assertEqual(zoom["panels"][0]["indices"], tuple(self.item.window))
        expected = self.item.reference([[i for bounds in zoom["region"]["indices"] for i in bounds]])
        self.assertEqual(zoom["region"]["total"], expected[0])
        summary = self.call("measure", dict(self.args, image_id=zoom["image_id"], operation="stats",
                                            region=[0, 0, 1, 1]))
        self.assertEqual(summary["measured"]["indices"]["E"], tuple(self.item.window))
        self.session.results[ref["result_id"]].expires = 0
        self.assertEqual(self.session.call("observe_plot", point)["error_code"], "result_expired")
        self.session.revoke(end_turn=True)
        self.session = self.grant()
        self.assertEqual(self.session.call("observe_plot", point)["reason"], "image_expired")
        self.approval.assert_not_called()

    def test_preview_recheck_does_not_fill_the_gap_between_disjoint_boxes(self):
        boxes = [self.item.box, [22, 25, 21, 24]]
        ref = self.temp(operation="map", boxes=boxes, ranges={"E": self.item.window})
        preview = self.call("preview", dict(ref, image=True))
        point = dict(self.args, image_id=preview["image_id"], region=[0, 0, 1, 1])
        zoom = self.call("observe_plot", point)
        self.assertEqual(zoom["region"]["total"], self.item.reference(boxes)[0])
        self.assertEqual(zoom["region"]["valid"], 11 * 11 + 4 * 4)
        error = self.session.call("measure", dict(point, operation="stats"))
        self.assertEqual(error["field"], "image_id")

    def test_cross_turn_panel_three_rebound_only_with_same_grant_and_axes(self):
        self.session = self.grant("auto")
        chart = self.call("observe_plot", dict(self.target, plane="xz", indices=[9, 6, 19]))
        self.session.take_image(chart["image_id"])
        ref = dict(self.args, image_id=chart["image_id"], panel=3, region=[.3, .2, .6, .7])
        self.session.revoke(end_turn=True)
        self.session = self.grant("auto")
        zoom = self.call("observe_plot", dict(ref, zoom=True))
        self.assertTrue(zoom["redrawn"])
        self.assertNotEqual(zoom["image_id"], chart["image_id"])
        self.assertEqual(zoom["panels"][0]["indices"], (19, 19))
        self.approval.assert_not_called()
        measured = self.call("measure", dict(ref, operation="stats"))
        self.assertEqual(measured["measured"]["total"], zoom["region"]["total"])
        self.window.core.coords["X"][0] -= .25
        self.assertEqual(self.session.call("observe_plot", ref)["reason"], "image_expired")
        self.window.core.coords["X"][0] += .25
        self.session.revoke()
        self.session = self.grant()
        self.assertEqual(self.session.call("observe_plot", ref)["reason"], "image_expired")
        self.approval.assert_not_called()

    def test_dos_placeholder_corrected_and_resume_does_not_rebuild(self):
        create = dict(self.target, action="energy_dos", request_id="dos")
        receipt = self.call("create_result", create)
        count = len(self.ws.page_specs)
        dest = dict(self.target, page_id=receipt["page_id"])
        turn = Turn(Settings("fake"), self.session.available(), "读取 DOS")
        def batch(*calls):
            turn.receive(dict(choices=[dict(message=dict(tool_calls=[
                dict(id=str(i), function=dict(name=name, arguments=json.dumps(args)))
                for i, (name, args) in enumerate(calls)]))]))
            return [turn.execute_next(self.session)[2] for _ in calls]
        page, chart = batch(("describe_page", dest), ("observe_plot", dict(dest, revision="placeholder")))
        self.assertTrue(chart["ok"], chart)
        self.assertEqual(chart["curve_count"], 1)
        self.assertEqual(self.session.call("inspect_controls", self.target)["reason"], "focus_changed")
        self.session.revoke(end_turn=True)
        self.memory.verify(self.window.source_manager, self.root)
        self.session = self.grant()
        self.assertEqual(self.session.call("create_result", dict(create, request_id="another"))["error_code"],
                         "repeated_operation")
        self.assertEqual(len(self.ws.page_specs), count)

    def test_unknown_write_never_retried(self):
        actual = self.session._execute
        def lost(name, args):
            actual(name, args)
            raise OSError("private")
        create = dict(self.target, action="energy_dos", request_id="dos")
        before = len(self.ws.page_specs)
        with patch.object(self.session, "_execute", side_effect=lost):
            unknown = self.session.call("create_result", create)
            self.assertEqual(unknown["error_code"], "write_unknown")
            self.assertEqual(unknown["new_page_ids"], [self.ws.current_page_id])
        self.assertEqual(len(self.ws.page_specs), before+1)
        self.assertEqual(self.session.call("create_result", dict(create, request_id="retry"))["error_code"],
                         "write_unknown")
        with self.assertRaisesRegex(Rejected, "write_unknown"):
            self.memory.verify(self.window.source_manager, self.root)

    def test_nonfocused_source_mcp_numeric_no_image_and_detailed_invalid_args(self):
        self.load("other.npz")
        focus = self.ws.current_page_id
        session = AgentSession(self.window, [self.target["source_id"]])
        server = Protocol(lambda _: session, Mock())
        def rpc(method, **params):
            return server.receive(dict(jsonrpc="2.0", id=2, method=method, params=params))
        rpc("initialize", clientInfo={})
        server.receive(dict(jsonrpc="2.0", method="notifications/initialized"))
        args = self.args | self.scan
        reply = rpc("tools/call", name="measure", arguments=args)
        payload = json.loads(reply["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"], payload)
        self.assertNotIn("y_data", str(payload))
        self.assertNotIn("image_id", str(payload))
        error = rpc("tools/call", name="measure", arguments=dict(args, boxes=[[]]))["error"]
        self.assertEqual(error["data"]["field"], "boxes")
        self.assertEqual(self.ws.current_page_id, focus)
        session.revoke()
        self.assertFalse(session.results)

    def test_both_artifacts_publish_to_nonfocused_source_and_keep_active_workspace(self):
        self.load("second.npz", scan="temperature")
        manager = self.window.source_manager
        original = self.target["source_id"]
        active, focus = manager.active_id, self.ws.current_page_id
        active_pages = set(manager.get(active).page_ids)
        before = set(manager.get(original).page_ids)
        for artifact, options in (("slice_dos", self.scan),
                                  ("slice_xy", dict(operation="map", ranges={"E": self.item.window}))):
            ref = self.temp(**options)
            self.call("preview", ref)
            receipt = self.call("commit_result", dict(self.commit(ref, artifact), request_id=artifact))
            pid = receipt["result_page_id"]
            self.assertTrue(manager.owns_page(original, pid))
            info = self.call("describe_page", dict(self.target, page_id=pid))
            self.assertEqual(info["source_page_id"], self.target["page_id"])
            self.assertEqual(list(info["measured"]["indices"]["E"]), self.item.window)
            self.assertNotEqual(info["axes"]["delay"]["label"], "Scan (K)")
            self.assertEqual((manager.active_id, self.ws.current_page_id), (active, focus))
            self.assertEqual(set(manager.get(active).page_ids), active_pages)
        self.assertEqual(len(set(manager.get(original).page_ids) - before), 2)

    def test_temporary_results_are_bounded_and_eviction_invalidates_an_old_preview(self):
        first = self.temp(**self.scan)
        self.call("preview", first)
        for _ in range(agent_analysis.MAX_RESULTS):
            self.temp(operation="stats", boxes=[self.item.box])
        self.assertEqual(len(self.session.results), agent_analysis.MAX_RESULTS)
        error = self.session.call("commit_result", self.commit(first))
        self.assertEqual(error["error_code"], "result_expired")
        self.confirm.assert_not_called()

    def test_close_source_releases_results_and_outgoing_image(self):
        self.temp(**self.scan)
        image = self.call("observe_plot", dict(self.args, indices=[1]))
        self.assertTrue(self.window.close_source(self.target["source_id"]))
        self.assertFalse(self.session.active)
        self.assertFalse(self.session.results)
        self.assertFalse(self.memory.plots)
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.session.take_image(image["image_id"])

    def test_frame_change_requires_choice_and_selection_reuse_is_not_equivalence(self):
        ref = self.temp(**self.scan)
        params = self.ws.current_spec().params
        params["time_interval"] = AxisInterval.from_indices(
            self.item.coords["delay"], 1, 1, locked=True, axis_key="delay").as_dict()
        changed = self.session.call("preview", ref)
        self.assertEqual(changed["error_code"], "result_expired")
        boxes = self.window.selection_controller.page_selections
        page = self.target["page_id"]
        box = CropSelection("3d", ("X", "Y", "E"), (-.1, .1, -.2, .2, -1., 1.))
        self.assertEqual(boxes.add(page, box), 1)
        before = self.call("describe_page", self.target)
        boxes.remove(page, 1)
        self.assertEqual(boxes.add(page, box), 1)
        result = self.session.call("run_selection_edc", dict(
            self.target, revision=before["revision"], request_id="new", register=True, selection_ids=["1"]))
        self.assertTrue(result["ok"], result)

    def test_changing_grant_while_confirming_cancels_publication(self):
        self.session = self.grant("ask")
        ref = self.temp(**self.scan)
        self.call("preview", ref)
        before = set(self.ws.page_specs)
        self.confirm.side_effect = lambda *_: self.session.update([], None, "ask") or True
        self.assertEqual(self.session.call("commit_result", self.commit(ref))["error_code"], "revoked")
        self.assertEqual(before, set(self.ws.page_specs))
        self.assertFalse(self.session.results)

    def test_index_energy_and_static_page_cannot_be_claimed_as_scan(self):
        self.load("static.npz", energy=False, scan=None)
        self.target = dict(source_id=self.window.source_manager.active_id, page_id=self.ws.current_page_id)
        self.session = self.grant()
        page = self.call("describe_page", self.target)
        self.assertEqual(page["axes"]["E"]["label"], "E (index)")
        args = dict(self.target, revision=page["revision"])
        self.assertEqual(self.session.call("measure", args | self.scan)["error_code"], "no_scan")

    def test_temperature_keeps_its_units_and_does_not_become_delay(self):
        self.load("sweep.npz", scan="temperature")
        self.target = dict(source_id=self.window.source_manager.active_id, page_id=self.ws.current_page_id)
        self.session = self.grant()
        page = self.call("describe_page", self.target)
        self.assertEqual(page["axes"]["delay"]["label"], "Scan (K)")
        self.args = dict(self.target, revision=page["revision"])
        ref = self.temp(**self.scan)
        self.call("preview", ref)
        pid = self.call("commit_result", self.commit(ref))["result_page_id"]
        context = self.window._compute_render_context(self.ws.page_by_id(pid))
        np.testing.assert_array_equal(context["x_data"], [2., 40., 80., 120., 300.])
        self.assertNotIn("Time", context["title"])

    def test_local_preview_and_confirmation_separate_observations_and_criterion(self):
        from bandscope.ui.agent_common import measurement_text

        self.session = self.grant("ask")
        self.session.show_preview = Mock()
        options = dict(roi_axes=["E", "X"], boxes=[[1, 3, 5, 8], [2, 6, 4, 9]], ranges={"Y": [2, 4]})
        ref = self.temp(operation="stats", border=1, **options)
        self.call("preview", ref)
        png, detail = self.session.show_preview.call_args.args
        self.assertIsNone(png)
        self.assertIn("EX 外圈背景", measurement_text(detail))
        self.assertIn("E 1–3 / X 5–8", measurement_text(detail))
        self.assertNotIn("模型给出的判据", measurement_text(detail))
        ref = self.temp(operation="scan", **options)
        self.call("preview", ref)
        self.call("commit_result", self.commit(ref))
        text = measurement_text(self.confirm.call_args.args[1])
        self.assertIn("模型给出的判据", text)
        self.assertIn("待确认", text)
        self.assertIn("抽查积分", text)
        self.assertIn("多框并集", text)

    def test_no_registration_after_cancellation_during_worker(self):
        import threading
        from PyQt5.QtCore import QTimer

        stopped = threading.Event()
        before = set(self.ws.page_specs)
        def slow(source, options, check):
            try:
                while True:
                    check()
                    stopped.wait(.005)
            finally:
                stopped.set()
        with patch("bandscope.app.agent_analysis.measure", slow):
            QTimer.singleShot(20, self.session.revoke)
            reply = self.session.call("measure", self.args | self.scan)
        self.assertEqual(reply["error_code"], "revoked")
        self.assertTrue(stopped.wait(timeout=2))
        self.assertFalse(self.session.results)
        self.assertEqual(set(self.ws.page_specs), before)

    def test_measure_background_entry_matches_sync_and_registers(self):
        sync = self.session.call("measure", self.args | {"operation": "stats"})
        self.assertTrue(sync["ok"], sync)
        target = resolve_target(
            self.window, EdcAnalysisRequest(self.target["source_id"], self.target["page_id"]))
        page = self.call("describe_page", self.target)
        source, options = agent_analysis.prepare_measure(
            self.session, target, page, {"operation": "stats"})
        self.assertEqual(options["operation"], "stats")
        jobs = JobRunner()
        handle = jobs.submit(
            lambda token, progress: agent_analysis.compute_measure(
                source, options, cancel_token=token, progress=progress),
            kind="measure",
            session_id="session-a",
            task_id="task-a",
            batch_id="batch-a",
        )
        delivered = []
        self.assertTrue(wait_until(lambda: delivered.extend(jobs.drain()) or bool(delivered)))
        self.assertEqual(delivered, [handle])
        self.assertEqual(handle.progress, 1.0)
        self.assertEqual(handle.message, "只读测量计算完成")
        value = handle.result
        self.assertEqual(value.summary, sync["measured"])
        background = agent_analysis.finish_measure(self.session, target, page, options, value)
        self.assertTrue(background["ok"], background)
        self.assertIn(background["result_id"], self.session.results)
        self.assertEqual(background["measured"], sync["measured"])
        self.assertEqual(background["axes"], sync["axes"])
        self.assertEqual(background["summary"], sync["summary"])
        self.assertEqual(
            {key: item for key, item in background.items() if key != "result_id"},
            {key: item for key, item in sync.items() if key != "result_id"},
        )

    def test_measure_background_cancel_stops_worker_promptly(self):
        target = resolve_target(
            self.window, EdcAnalysisRequest(self.target["source_id"], self.target["page_id"]))
        page = self.call("describe_page", self.target)
        source, options = agent_analysis.prepare_measure(
            self.session, target, page, {"operation": "stats"})
        started = threading.Event()
        stopped = threading.Event()

        def slow(source_arg, options_arg, check):
            started.set()
            try:
                while True:
                    check()
                    stopped.wait(0.005)
            finally:
                stopped.set()

        jobs = JobRunner()
        with patch("bandscope.app.agent_analysis.measure", slow):
            handle = jobs.submit(
                lambda token, progress: agent_analysis.compute_measure(
                    source, options, cancel_token=token, progress=progress),
                kind="measure",
            )
            self.assertTrue(started.wait(3.0))
            self.assertTrue(handle.cancel())
            self.assertTrue(stopped.wait(2.0))
            self.assertTrue(wait_until(
                lambda: handle.state == "cancelled" and handle.ended_at is not None))
            self.assertEqual(jobs.drain(), [])
            self.assertIsNone(handle.result)
            self.assertFalse(self.session.results)

        token = CancelToken()
        token.cancel()
        with self.assertRaises(Rejected):
            agent_analysis.compute_measure(source, options, cancel_token=token)
