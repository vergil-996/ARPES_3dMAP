"""Overlapping sessions in one host with scripted model responses."""
from __future__ import annotations

import gc
import json
import sys
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.credentials import Provider
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._parity_flow_support import process_events, wait_until


def reply(*calls):
    message = {"role": "assistant", "content": "" if calls else "已核对回执。"}
    if calls:
        message["tool_calls"] = [
            {"id": cid, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
            for cid, tool, args in calls
        ]
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


class Interval:
    """Observe actual function entry/exit, including work returning after cancellation."""

    def __init__(self):
        self.ready = threading.Event()
        self.release = threading.Event()
        self.start = self.end = self.thread = None

    def __enter__(self):
        self.thread = threading.get_ident()
        self.start = time.perf_counter_ns()
        return self

    def hold(self):
        self.ready.set()
        if not self.release.wait(timeout=15):
            raise TimeoutError("concurrent test barrier not released")

    def __exit__(self, *exc):
        self.end = time.perf_counter_ns()


class AgentParallelStressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "settings").mkdir()
        (self.root / "settings/builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.root / "derived"), "backend_mode": "CPU"}),
            encoding="utf-8",
        )
        self.kernel = KernelRuntime(data_root=self.root, load_external_plugins=False)
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.agent.config.model_fetcher = lambda *_: []
        self.agent.config.set_unsaved(Provider("0" * 16, "offline", "http://localhost", "deepseek-flash", ""))
        self.agent.set_authorization_level("auto")
        self.ws = self.agent.workspace
        workspace = self.kernel.active_instance("builtin.workspace").plugin.service
        self.admission = sys.modules[workspace._view_admission.__module__]
        self.configure_view_memory(workspace)
        self.clients = []
        self.intervals = []
        self.refs = []
        self.addCleanup(self._release_all)

    def configure_view_memory(self, workspace):
        # Fix only the OS memory reading for the tiny synthetic views.
        # Keep the real view admission rules and job scheduler in place.
        memory = patch.object(self.admission, "_available_memory_bytes", return_value=2 * 1024**3)
        memory.start()
        self.addCleanup(memory.stop)

    def _release_all(self):
        for interval in self.intervals:
            interval.release.set()
        wait_until(lambda: all(not i.start or i.end for i in self.intervals), timeout=3, app=self.app)

    def interval(self):
        gate = Interval()
        self.intervals.append(gate)
        return gate

    def wait(self, predicate):
        if not wait_until(predicate, timeout=8, app=self.app):
            status = [(c.ctrl.state, c.ctrl.last_error, c.delivered,
                       [r.get("error_code") for r in c.receipts]) for c in self.clients]
            self.fail(f"{status} {self.agent.jobs.stats()}")

    def source(self, value):
        path = self.root / f"cube-{value}.npz"
        np.savez(path, data=np.full((4, 5, 6), value, dtype=np.float32),
                 kx=np.arange(4), ky=np.arange(5), energy=np.arange(6))
        loaded = self.agent.shell.execute_command(
            "builtin.data.load_source", path=str(path), auto_open=False, activate=False,
        )
        self.assertTrue(loaded.ok and loaded.result.ok, loaded)
        return loaded.result.source_id

    def client(self, value):
        sid = self.source(value)
        page = self.ws.create_page("builtin:home", source_id=sid, open_view=True, activate=True)
        self.assertTrue(page.ok, page)
        return self.bound_client(value, sid, page.page_id)

    def bound_client(self, value, sid, page_id):
        session = self.agent.create_session(f"work {value}", activate=False, persist=False)
        self.agent.toggle_source(session.id, sid, True)
        self.assertTrue(self.agent.set_session_target(session.id, sid, page_id)["ok"])
        ctrl = self.agent.controller(session.id)
        client = SimpleNamespace(ctrl=ctrl, session=session, source=sid, page=page_id, value=value,
                                 request=self.interval(), worker=self.interval(), receipts=[], delivered=[])
        self.clients.append(client)
        return client

    def start(self, client, first, followup=None):
        def scripted(settings, body, timeout, on_delta=None):
            message = body["messages"][-1]
            if message["role"] != "tool":
                with client.request:
                    client.request.hold()
                    return first
            tail = []
            for item in reversed(body["messages"]):
                if item["role"] != "tool":
                    break
                tail.append(item)
            for item in reversed(tail):
                client.receipts.append(json.loads(item["content"]))
                client.delivered.append(item["tool_call_id"])
            return followup(client.receipts[-1]) if followup else reply()

        client.ctrl.transport = scripted
        accepted = client.ctrl.send("请核对本页的强度统计。", wait=False)
        self.assertTrue(accepted["ok"], accepted)

    def observe_numeric_jobs(self, extra_gates=None):
        # The kernel may load its bundled agent in a distinct package namespace.
        operations = sys.modules[type(self.agent).__module__].operations
        compute = operations.compute_numeric_measurement
        gates = {c.page: c.worker for c in self.clients}

        def measured(prepared, args, **kwargs):
            gate = (extra_gates or {}).get((prepared.page_id, args["operation"]), gates[prepared.page_id])
            with gate:
                outcome = compute(prepared, args, **kwargs)
                self.refs.append(weakref.ref(outcome["_internal"]["mask"]))
                gate.hold()
                return outcome

        return patch.object(operations, "compute_numeric_measurement", new=measured)

    def overlap(self, *intervals):
        self.assertEqual(len({i.thread for i in intervals}), len(intervals))
        self.assertNotIn(threading.get_ident(), {i.thread for i in intervals})
        self.assertLess(max(i.start for i in intervals), min(i.end for i in intervals))

    def drained(self):
        self.wait(lambda: self.agent.jobs.stats()["running_heavy"] == 0 and not self.agent.jobs.pending_count())
        stats = self.agent.jobs.stats()
        for key in ("pending", "running", "running_heavy", "running_bytes", "pending_bytes", "undelivered_bytes"):
            self.assertEqual(stats[key], 0, stats)

    def check_stats(self, client):
        receipt = client.receipts[0]
        self.assertTrue(receipt["ok"], receipt)
        saved = self.agent._measure_results[receipt["result_id"]]
        self.assertEqual(saved["session_id"], client.session.id)
        self.assertEqual((saved["source_id"], saved["page_id"]), (client.source, client.page))
        self.assertEqual(saved["measured"]["mean"], client.value)
        self.assertEqual(saved["measured"]["count"], 4 * 5 * 6)

    def start_stats(self, *clients):
        for client in clients:
            self.start(client, reply(("stats", "measure", {"operation": "stats"})))
        self.wait(lambda: all(c.request.ready.is_set() for c in clients))

    def close_clients(self, *clients):
        for client in clients:
            self.assertTrue(self.agent.close_session(client.session.id)["ok"])
        gc.collect()
        self.assertEqual(sum(ref() is not None for ref in self.refs), 0, "measurement masks retained")

    def check_interruption(self, *, revoke, regrant=False):
        a, b = self.client(3), self.client(7)
        with self.observe_numeric_jobs():
            for client in self.clients:
                self.start(client, reply(("stats", "measure", {"operation": "stats", "page_id": client.page})))
            self.wait(lambda: all(c.request.ready.is_set() for c in self.clients))
            for client in self.clients:
                client.request.release.set()
            self.wait(lambda: all(c.worker.ready.is_set() for c in self.clients))
            self.assertEqual(self.agent.jobs.stats()["running_heavy"], 2)
            jobs = self.agent.jobs.list(session_id=a.session.id, active_only=True)
            self.assertEqual(len(jobs), 1)
            closures = [weakref.ref(job._fn) for job in jobs if job._fn is not None]
            if revoke:
                self.agent.toggle_source(a.session.id, a.source, False)
                if regrant:
                    self.agent.toggle_source(a.session.id, a.source, True)
            else:
                a.ctrl.stop()
            b.worker.release.set()
            self.wait(lambda: b.ctrl.state == "idle")
            self.assertIsNone(a.worker.end)
            self.check_stats(b)
            a.worker.release.set()
            self.wait(lambda: a.ctrl.state in ("idle", "error") and a.worker.end)
            self.drained()
        self.overlap(a.request, b.request)
        self.overlap(a.worker, b.worker)
        self.assertFalse(any(r.get("ok") for r in a.receipts))
        with self.subTest(check="discard late measurement"):
            self.assertEqual(set(self.agent._measure_results), {b.receipts[0]["result_id"]})
        self.close_clients(a, b)
        self.assertEqual(sum(ref() is not None for ref in closures), 0, "worker still retains input")

    def test_stopping_one_session_discards_late_worker_result_only_for_that_session(self):
        self.check_interruption(revoke=False)

    def test_revoking_one_source_does_not_block_the_other_session(self):
        self.check_interruption(revoke=True)

    def test_regrant_does_not_revive_a_worker_from_before_revocation(self):
        self.check_interruption(revoke=True, regrant=True)

    def test_cancelled_worker_keeps_its_memory_charge_until_it_exits(self):
        a, b = self.client(3), self.client(7)
        jobs = self.agent.jobs
        with self.observe_numeric_jobs():
            self.start_stats(a, b)
            a.request.release.set()
            self.wait(a.worker.ready.is_set)
            job, = jobs.list(session_id=a.session.id, active_only=True)
            self.assertGreater(job.estimate_bytes, 0)
            # Leave a free CPU slot but no memory for a second identical read.
            with patch.object(jobs, "max_memory_bytes", job.estimate_bytes):
                b.request.release.set()
                self.wait(lambda: jobs.pending_count() == 1)
                a.ctrl.stop()
                held = jobs.stats()
                self.assertEqual(held["running_heavy"], 1)
                self.assertEqual(held["running_bytes"], held["max_memory_bytes"])
                self.assertEqual(held["pending_bytes"], job.estimate_bytes)
                self.assertIsNone(b.worker.start)
                a.worker.release.set()
                self.wait(b.worker.ready.is_set)
                b.worker.release.set()
                self.wait(lambda: b.ctrl.state == "idle")
                self.drained()
        self.overlap(a.request, b.request)
        self.assertLess(a.worker.end, b.worker.start)
        self.check_stats(b)
        self.assertEqual(set(self.agent._measure_results), {b.receipts[0]["result_id"]})
        self.close_clients(a, b)

    def test_close_after_worker_success_before_ui_delivery_preserves_shared_page_reader(self):
        a = self.client(13)
        b = self.bound_client(a.value, a.source, a.page)
        with self.observe_numeric_jobs({(a.page, "profile"): a.worker}):
            self.start(a, reply(("read", "measure", {"operation": "profile", "axis": "E"})))
            self.start(b, reply(("read", "measure", {"operation": "stats"})))
            self.wait(lambda: all(c.request.ready.is_set() for c in self.clients))
            for client in self.clients:
                client.request.release.set()
            self.wait(lambda: all(c.worker.ready.is_set() for c in self.clients))
            job, = self.agent.jobs.list(session_id=a.session.id, active_only=True)
            a.worker.release.set()
            # Withhold UI ticks until A has a completed but undelivered payload.
            self.assertTrue(wait_until(job.done, timeout=3))
            self.assertFalse(job.delivered)
            self.assertIsNotNone(job._result)
            self.assertTrue(self.agent.close_session(a.session.id)["ok"])
            self.assertIsNone(job._result)
            self.assertIsNone(b.worker.end)
            b.worker.release.set()
            self.wait(lambda: b.ctrl.state == "idle")
            self.drained()
        self.overlap(a.request, b.request)
        self.overlap(a.worker, b.worker)
        self.assertNotIn(a.session.id, self.agent._controllers)
        self.assertNotIn(a.session.id, self.agent._sessions)
        self.assertEqual(a.receipts, [])
        self.check_stats(b)
        self.assertEqual(set(self.agent._measure_results), {b.receipts[0]["result_id"]})
        self.close_clients(b)

    def test_unopened_page_after_resource_refusal_is_still_readable_in_parallel(self):
        a = self.client(3)
        source = self.source(7)
        with patch.object(self.admission, "_available_memory_bytes", return_value=128 * 1024**2):
            page = self.ws.create_page("builtin:home", source_id=source, open_view=True, activate=True)
        self.assertFalse(page.ok)
        self.assertEqual(page.code, "view_limit")
        self.assertTrue(page.page_registered and not page.view_opened)
        b = self.bound_client(7, source, page.page_id)
        with self.observe_numeric_jobs():
            self.start_stats(a, b)
            for client in self.clients:
                client.request.release.set()
            self.wait(lambda: all(c.worker.ready.is_set() for c in self.clients))
            for client in self.clients:
                client.worker.release.set()
            self.wait(lambda: a.ctrl.state == b.ctrl.state == "idle")
            self.drained()
        self.overlap(a.request, b.request)
        self.overlap(a.worker, b.worker)
        self.check_stats(a)
        self.check_stats(b)
        self.assertEqual(self.ws.active_page().page_id, a.page)
        self.assertNotIn(b.page, {v.page_id for v in self.ws.list_views()})
        self.close_clients(a, b)

    def test_ten_sessions_charge_memory_and_cancel_only_one_queued_reader(self):
        clients = [self.client(value) for value in range(1, 11)]
        self.assertLessEqual({c.page for c in clients}, {v.page_id for v in self.ws.list_views()})
        stopped = clients[-1]
        jobs = self.agent.jobs
        with self.observe_numeric_jobs():
            self.start_stats(*clients)
            for client in clients[:2]:
                client.request.release.set()
                self.wait(client.worker.ready.is_set)
            for client in clients[2:]:
                client.request.release.set()
            self.wait(lambda: jobs.pending_count() == 8)
            peak = jobs.stats()
            self.assertEqual(peak["running_heavy"], 2)
            queued, = jobs.list(session_id=stopped.session.id, active_only=True)
            self.assertIsNone(queued.started_at)
            stopped.ctrl.stop()
            self.assertEqual(jobs.pending_count(), 7)
            self.assertIsNone(queued._fn)
            for client in clients[:-1]:
                client.worker.release.set()
            self.wait(lambda: all(c.ctrl.state == "idle" for c in clients))
            self.drained()
        self.overlap(*(c.request for c in clients))
        self.overlap(clients[0].worker, clients[1].worker)
        self.assertIsNone(stopped.worker.start)
        self.assertEqual(stopped.receipts, [])
        for client in clients[:-1]:
            self.check_stats(client)
        self.assertEqual(len(self.agent._measure_results), 9)
        self.close_clients(*clients)
        self.assertGreater(peak["running_bytes"], 0, peak)
        self.assertGreater(peak["pending_bytes"], 0, peak)

    def test_three_overlapping_sessions_repeat_one_write_per_session_without_crossing_targets(self):
        a, b, c = self.client(3), self.client(7), self.client(11)
        before = {page.page_id for page in self.ws.list_pages()}

        def publish(client):
            def followup(receipt):
                # Repeat the identical write in a later model response. Both the
                # call IDs and request ID intentionally repeat across sessions.
                count = len(client.receipts)
                if not receipt.get("ok") or count > 2:
                    return reply()
                return reply((f"store-{count}", "commit_result", {
                    "page_id": client.page, "result_id": client.receipts[0]["result_id"],
                    "criterion": "Sum over X and Y", "artifact": "slice_dos",
                    "request_id": "same-write",
                }))
            return followup

        with self.observe_numeric_jobs():
            for client in self.clients:
                self.start(client, reply(("profile", "measure", {
                    "operation": "profile", "axis": "E",
                })), publish(client))
            self.wait(lambda: all(client.request.ready.is_set() for client in self.clients))
            for client in (a, b):
                client.request.release.set()
                self.wait(client.worker.ready.is_set)
            c.request.release.set()
            self.wait(lambda: self.agent.jobs.pending_count() == 1)
            self.assertIsNone(c.worker.start)
            self.assertTrue(self.agent.switch_session(a.session.id)["ok"])
            self.assertTrue(self.ws.activate_page(c.page).ok)
            b.worker.release.set()
            self.wait(c.worker.ready.is_set)
            self.wait(lambda: b.ctrl.state == "idle")
            c.worker.release.set()
            self.wait(lambda: c.ctrl.state == "idle")
            self.assertIsNone(a.worker.end)
            a.worker.release.set()
            self.wait(lambda: a.ctrl.state == "idle")
            self.drained()
        self.overlap(a.request, b.request, c.request)
        self.overlap(a.worker, b.worker)
        self.overlap(a.worker, c.worker)
        self.assertLess(b.worker.end, c.worker.start)
        self.assertEqual(self.agent.active_session_id, a.session.id)
        self.assertEqual(self.ws.active_page().page_id, c.page)
        created = set()
        for client in self.clients:
            self.assertEqual(len(client.receipts), 3, client.receipts)
            measured, first, repeated = client.receipts
            self.assertTrue(first["ok"] and repeated["ok"], client.receipts)
            self.assertEqual(measured["page_id"], client.page)
            self.assertEqual(measured["source_id"], client.source)
            self.assertEqual(first["result_page_id"], repeated["result_page_id"])
            output = self.ws.get_page(first["result_page_id"])
            self.assertEqual(output.source_id, client.source)
            params = output.provenance["params"]
            self.assertEqual(params["source_page_id"], client.page)
            self.assertEqual(params["base_curve"]["y_data"], [4 * 5 * client.value] * 6)
            created.add(output.page_id)
        self.assertEqual(len(created), 3)
        self.assertEqual({page.page_id for page in self.ws.list_pages()} - before, created)
        self.assertEqual(len(self.agent._measure_results), 3)
        self.close_clients(a, b, c)

    def test_waiting_for_permission_blocks_only_the_writer(self):
        a, b, c = self.client(3), self.client(7), self.client(11)
        export = self.root / "exports"
        export.mkdir()
        self.assertTrue(self.agent.set_export_directory(export)["ok"])
        self.start(a, reply(("hold", "export_map", {
            "page_id": a.page, "fmt": "npz", "filename": "pending.npz", "request_id": "export",
        })))
        with self.observe_numeric_jobs():
            self.start_stats(b, c)
            self.wait(a.request.ready.is_set)
            a.request.release.set()
            self.wait(lambda: a.ctrl.state == "waiting_permission")
            for client in (b, c):
                client.request.release.set()
            self.wait(lambda: b.worker.ready.is_set() and c.worker.ready.is_set())
            for client in (b, c):
                client.worker.release.set()
            self.wait(lambda: b.ctrl.state == c.ctrl.state == "idle")
            self.drained()
        self.overlap(a.request, b.request, c.request)
        self.overlap(b.worker, c.worker)
        self.check_stats(b)
        self.check_stats(c)
        self.assertEqual(a.ctrl.state, "waiting_permission")
        card, = [v for v in a.ctrl.cards.values() if v.get("kind") == "permission" and v["status"] == "open"]
        self.assertEqual(card["tool"], "export_map")
        self.assertEqual(a.ctrl.decline_permission(card["card_id"])["error_code"], "declined")
        self.wait(lambda: a.ctrl.state == "idle")
        self.assertEqual(a.receipts[0]["error_code"], "declined")
        self.assertEqual(list(export.iterdir()), [])
        self.close_clients(a, b, c)

    def test_delayed_first_measurement_allows_another_session_to_run_but_keeps_call_order(self):
        a, b = self.client(11), self.client(17)
        second = self.interval()
        with self.observe_numeric_jobs({(a.page, "profile"): second}):
            self.start(a, reply(("a-first", "measure", {"operation": "stats"}),
                                ("a-second", "measure", {"operation": "profile", "axis": "E"})))
            self.start(b, reply(("b-only", "measure", {"operation": "stats"})))
            self.wait(lambda: a.request.ready.is_set() and b.request.ready.is_set())
            a.request.release.set()
            self.wait(lambda: a.worker.ready.is_set() and second.ready.is_set())
            b.request.release.set()
            self.wait(lambda: self.agent.jobs.pending_count() == 1)
            second.release.set()
            self.wait(b.worker.ready.is_set)
            b.worker.release.set()
            self.wait(lambda: b.ctrl.state == "idle")
            self.assertEqual(b.delivered, ["b-only"])
            self.assertEqual(a.delivered, [])
            self.assertEqual(set(self.agent._measure_results), {b.receipts[0]["result_id"]})
            self.assertIsNone(a.worker.end)
            a.worker.release.set()
            self.wait(lambda: a.ctrl.state == "idle")
            self.drained()
        self.overlap(a.request, b.request)
        self.overlap(a.worker, second)
        self.overlap(a.worker, b.worker)
        self.assertEqual(a.delivered, ["a-first", "a-second"])
        self.check_stats(a)
        self.check_stats(b)
        self.assertEqual(len(self.agent._measure_results), 3)
        profile = self.agent._measure_results[a.receipts[1]["result_id"]]
        self.assertEqual((profile["session_id"], profile["page_id"]), (a.session.id, a.page))
        self.assertEqual(profile["curve"]["y"], [4 * 5 * a.value] * 6)
        del profile
        self.close_clients(a, b)
