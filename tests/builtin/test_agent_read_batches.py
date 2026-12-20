# -*- coding: utf-8 -*-
"""Phase 4B & 4C acceptance tests: read isolation and same-batch concurrency (B1–B4, C1–C6, D1)."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bandscope.builtin.agent import operations, read_batch
from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.jobs import JobRunner
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.contracts.agent import AuthorizationLevel
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import WorkspaceReceipt


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.plugin_id = "builtin.agent"
        self.data_dir = data_dir

    def settings_store(self):
        return None

    def contributions(self, _ext_id: str):
        return ()

    def publish(self, *_args, **_kwargs):
        return None


class _FakeWorkspace:
    def __init__(self, source_id: str, page_id: str, *, revision: str = "rev-1", title: str = "vol"):
        self.source_id = source_id
        self.page_id = page_id
        self.revision = revision
        self.title = title
        self._page = SimpleNamespace(
            page_id=page_id,
            source_id=source_id,
            page_kind="volume3d",
            title=title,
            state_version=1,
            provenance={"params": {}},
            revision=revision,
            params={},
        )
        self._source = SimpleNamespace(source_id=source_id, name=title, label=title)
        self._view = SimpleNamespace(view_id="view-1", page_id=page_id, source_id=source_id, view_state="active")

    def list_sources(self):
        return [self._source]

    def list_pages(self, source_id=None):
        if source_id is not None and source_id != self.source_id:
            return []
        return [self._page]

    def list_views(self):
        return [self._view]

    def get_page(self, page_id: str):
        return self._page if page_id == self.page_id else None

    def active_page(self):
        return self._page

    def active_view(self):
        return self._view

    def get_source(self, source_id: str):
        return self._source if source_id == self.source_id else None

    def activate_page(self, page_id: str):
        return WorkspaceReceipt(ok=(page_id == self.page_id), page_id=page_id)


def _make_snapshot(arr: np.ndarray, *, data_generation: int = 1, e_flipped: bool = False) -> DataSnapshot:
    nx, ny, ne = arr.shape
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="src-1",
        page_id="page-1",
        view_id="view-1",
        data_generation=int(data_generation),
        array=arr,
        axes=(
            AxisSpec(role="X", label="kx", unit="1/A", values=np.linspace(-1.0, 1.0, nx) ** 3, is_monotonic=True, is_uniform=False),
            AxisSpec(role="Y", label="ky", unit="1/A", values=np.linspace(1.0, -1.0, ny), is_monotonic=True, is_uniform=True),
            AxisSpec(role="E", label="E", unit="eV", values=np.linspace(0.5, -1.5, ne), is_monotonic=True, is_uniform=True),
        ),
        e_flipped=e_flipped,
    )


def _make_runtime(
    tmp: Path,
    *,
    snapshot: DataSnapshot | None = None,
    workspace: _FakeWorkspace | None = None,
    max_heavy: int = 2,
    max_memory_bytes: int = 512 * 1024 * 1024,
) -> AgentRuntime:
    from bandscope.kernel.projects import ProjectStore
    from bandscope.builtin.agent.projects import ProjectService
    data_svc = None
    holder = None
    if snapshot is not None:
        holder = {"snap": snapshot}

        class _DataSvc:
            def capture_view_data(self, page_id=None, scope=None, **kw):
                return holder["snap"]

        data_svc = _DataSvc()
    rt = AgentRuntime(
        _FakeCtx(tmp / "agent-data"),
        workspace=workspace,
        data=data_svc,
        session_root=tmp / "sessions",
    )
    rt.jobs = JobRunner(max_heavy=max_heavy, max_memory_bytes=max_memory_bytes)
    if holder is not None:
        rt._snapshot_holder = holder  # type: ignore[attr-defined]
    from bandscope.builtin.agent.credentials import Provider
    provider = Provider(
        id="0123456789abcdef",
        name="Mock",
        endpoint="https://example.invalid/v1",
        model="deepseek-flash",
        key="mock-key",
    )
    rt.config.save(provider, active=provider.id)
    rt.config.set_temp_key(provider.id, "mock-key")
    rt.set_authorization_level(AuthorizationLevel.AUTO)
    return rt


def _make_project(rt: AgentRuntime, project_id: str = "demo_proj") -> Path:
    rt.projects.store.create(project_id, name="Demo")
    rt.projects.store.write_file(
        project_id,
        "entry.py",
        ("class Plugin:\n    pass\n" + "\n".join(f"L{i} = {i}" for i in range(1, 30)) + "\n").encode("utf-8"),
        summary="seed entry",
    )
    rt.projects.store.write_file(project_id, "crlf.txt", b"\xef\xbb\xbfline1\r\nline2\r\nline3", summary="seed crlf")
    rt.projects.store.write_file(project_id, "bad_utf8.txt", b"\xff\xfe\x00invalid", summary="seed bad utf8")
    return rt.projects.project_dir(project_id)


def _tool_reply(calls):
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                    for cid, name, args in calls
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _final_reply(text="done"):
    return {
        "choices": [{
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


class NumericMeasurementSplitTests(unittest.TestCase):
    """B1–B2: prepare / compute / register equivalence and stale invalidation."""

    def test_b1_all_four_ops_match_serial_and_register_once(self):
        rng = np.random.default_rng(42)
        arr = rng.normal(10.0, 2.0, size=(12, 10, 14)).astype(np.float64)
        arr[2, 3, 4] = np.nan
        snap = _make_snapshot(arr, e_flipped=True)
        ws = _FakeWorkspace("src-1", "page-1", revision="rev-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), snapshot=snap, workspace=ws)
            try:
                sess = rt.active_session()
                rt.set_session_target(sess.id, "src-1", "page-1")
                cases = [
                    {"page_id": "page-1", "operation": "stats", "ranges": {"X": [1, 6], "Y": [2, 7], "E": [3, 9]}, "border": 1},
                    {"page_id": "page-1", "operation": "profile", "axis": "E", "boxes": [[1, 4, 2, 5], [5, 8, 3, 6]]},
                    {"page_id": "page-1", "operation": "peaks", "axis": "E", "layers": [2, 3], "top_n": 3},
                    {"page_id": "page-1", "operation": "map", "axis": "E", "ranges": {"E": [2, 6]}},
                ]
                for args in cases:
                    serial = operations.measure(rt, sess, args)
                    prepared = operations.prepare_numeric_view(rt, sess, args)
                    computed = operations.compute_numeric_measurement(prepared, args)
                    split = operations.register_numeric_measurement(rt, sess, prepared, computed, reverify=True)
                    self.assertTrue(serial["ok"] and split["ok"])
                    self.assertNotEqual(serial["result_id"], split["result_id"])
                    self.assertEqual(serial["measured"], split["measured"])
                    self.assertEqual(serial["evidence"], split["evidence"])
            finally:
                rt.close()

    def test_b2_generation_change_and_revoke_discard_result(self):
        arr = np.ones((8, 8, 8), dtype=np.float64)
        snap = _make_snapshot(arr, data_generation=1)
        ws = _FakeWorkspace("src-1", "page-1", revision="rev-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), snapshot=snap, workspace=ws)
            try:
                sess = rt.active_session()
                rt.set_session_target(sess.id, "src-1", "page-1")
                args = {"page_id": "page-1", "operation": "stats"}
                prepared = operations.prepare_numeric_view(rt, sess, args)
                computed = operations.compute_numeric_measurement(prepared, args)
                # Mutate data_generation before registration
                rt._snapshot_holder["snap"] = _make_snapshot(arr * 2.0, data_generation=2)  # type: ignore[attr-defined]
                with self.assertRaises(Exception) as ctx:
                    operations.register_numeric_measurement(rt, sess, prepared, computed, reverify=True)
                self.assertEqual(getattr(ctx.exception, "code", ""), "stale_target")
                self.assertEqual(len(rt._measure_results), 0)
            finally:
                rt.close()


class ReadBatchConcurrencyTests(unittest.TestCase):
    """C1–C6, B3–B4: real barrier-synchronized overlap, ordering, safety, and limits."""

    def test_c1_measure_batch_overlaps_and_delivers_in_order(self):
        arr = np.arange(8 * 8 * 10, dtype=np.float64).reshape((8, 8, 10))
        snap = _make_snapshot(arr)
        ws = _FakeWorkspace("src-1", "page-1", revision="rev-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), snapshot=snap, workspace=ws, max_heavy=2)
            rt.set_read_batch_concurrency(measure=2)
            try:
                sess = rt.active_session()
                rt.set_session_target(sess.id, "src-1", "page-1")
                a_entered = threading.Event()
                b_entered = threading.Event()
                release_a = threading.Event()
                b_done = threading.Event()
                real_compute = operations.compute_numeric_measurement

                def controlled_compute(prepared, args, **kw):
                    tag = args.get("ranges", {}).get("E", [0])[0]
                    if tag == 0:  # call A
                        a_entered.set()
                        release_a.wait(timeout=5.0)
                    elif tag == 2:  # call B
                        b_entered.set()
                        res = real_compute(prepared, args, **kw)
                        b_done.set()
                        return res
                    return real_compute(prepared, args, **kw)

                requests = []
                replies = [
                    _tool_reply([
                        ("call-a", "measure", {"page_id": "page-1", "operation": "stats", "ranges": {"E": [0, 3]}}),
                        ("call-b", "measure", {"page_id": "page-1", "operation": "stats", "ranges": {"E": [2, 5]}}),
                        ("call-c", "measure", {"page_id": "page-1", "operation": "stats", "ranges": {"E": [4, 7]}}),
                    ]),
                    _final_reply("all measured"),
                ]

                def transport(settings, body, on_delta=None, cancel_token=None, **kw):
                    idx = len(requests)
                    requests.append(body)
                    return replies[min(idx, len(replies) - 1)]

                ctrl = ChatController(rt, sess.id, transport=transport)
                with mock.patch.object(operations, "compute_numeric_measurement", side_effect=controlled_compute):
                    ctrl.send("measure three windows")
                    # Wait until BOTH A and B have entered compute concurrently!
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not (a_entered.is_set() and b_entered.is_set()):
                        ctrl.tick()
                        time.sleep(0.005)
                    self.assertTrue(a_entered.is_set(), f"A did not start (state={ctrl.state}, err={ctrl.last_error})")
                    self.assertTrue(b_entered.is_set(), "B did not overlap with A!")
                    # Wait for B to finish while A is still blocked
                    self.assertTrue(b_done.wait(timeout=5.0))
                    for _ in range(5):
                        ctrl.tick()
                        time.sleep(0.005)
                    # B finished early -> MUST NOT register or send follow-up request!
                    self.assertEqual(len(rt._measure_results), 0)
                    self.assertEqual(len(requests), 1)
                    # Now release A -> A, B settle in order, then C runs, then ONE follow-up request
                    release_a.set()
                    state = ctrl.wait_idle(timeout=5.0)
                    self.assertEqual(state, "idle")
                self.assertEqual(len(requests), 2)
                tool_msgs = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
                self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call-a", "call-b", "call-c"])
                self.assertEqual(len(rt._measure_results), 3)
                self.assertEqual(ctrl._last_read_batch_metrics["max_concurrent_submitted"], 2)
                ctrl.close()
            finally:
                rt.close()

    def test_c1_project_read_batch_overlaps_and_matches_serial(self):
        ws = _FakeWorkspace("src-1", "page-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), workspace=ws, max_heavy=2)
            rt.set_read_batch_concurrency(read_project_file=2)
            try:
                _make_project(rt, "demo_proj")
                sess = rt.create_session("author")
                sess.work_mode = "authoring"
                sess.project_id = "demo_proj"
                rt.sessions_store.save(sess)

                serial_whole = rt.projects.read_file("demo_proj", "entry.py")
                serial_range = rt.projects.read_file("demo_proj", "entry.py", start_line=1, end_line=5)
                serial_crlf = rt.projects.read_file("demo_proj", "crlf.txt", start_line=1, end_line=3)
                serial_missing = rt.projects.read_file("demo_proj", "missing.py")

                a_entered = threading.Event()
                b_entered = threading.Event()
                release_a = threading.Event()
                real_read = rt.projects.read_file_raw_checked

                def controlled_read(pid, path, *, ranged=False):
                    if path == "entry.py":
                        a_entered.set()
                        release_a.wait(timeout=5.0)
                    elif path == "crlf.txt":
                        b_entered.set()
                    return real_read(pid, path, ranged=ranged)

                requests = []
                replies = [
                    _tool_reply([
                        ("r-1", "read_project_file", {"project_id": "demo_proj", "path": "entry.py"}),
                        ("r-2", "read_project_file", {"project_id": "demo_proj", "path": "crlf.txt", "start_line": 1, "end_line": 3}),
                        ("r-3", "read_project_file", {"project_id": "demo_proj", "path": "entry.py", "start_line": 1, "end_line": 5}),
                        ("r-4", "read_project_file", {"project_id": "demo_proj", "path": "missing.py"}),
                    ]),
                    _final_reply("read done"),
                ]

                def transport(settings, body, on_delta=None, cancel_token=None, **kw):
                    idx = len(requests)
                    requests.append(body)
                    return replies[min(idx, len(replies) - 1)]

                ctrl = ChatController(rt, sess.id, transport=transport)
                with mock.patch.object(rt.projects, "read_file_raw_checked", side_effect=controlled_read):
                    ctrl.send("read files")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not (a_entered.is_set() and b_entered.is_set()):
                        ctrl.tick()
                        time.sleep(0.005)
                    self.assertTrue(a_entered.is_set() and b_entered.is_set())
                    release_a.set()
                    state = ctrl.wait_idle(timeout=5.0)
                    self.assertEqual(state, "idle")

                tool_msgs = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
                self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["r-1", "r-2", "r-3", "r-4"])
                got_1 = json.loads(tool_msgs[0]["content"])
                got_2 = json.loads(tool_msgs[1]["content"])
                got_3 = json.loads(tool_msgs[2]["content"])
                got_4 = json.loads(tool_msgs[3]["content"])
                self.assertEqual(got_1["baseline"], serial_whole["baseline"])
                self.assertEqual(got_1["content"], serial_whole["content"])
                self.assertEqual(got_2["content"], serial_crlf["content"])
                self.assertEqual(got_2["baseline"], serial_crlf["baseline"])
                self.assertEqual(got_3["content"], serial_range["content"])
                self.assertFalse(got_4["ok"])
                self.assertEqual(got_4["error_code"], serial_missing["error_code"])
                ctrl.close()
            finally:
                rt.close()

    def test_c2_ineligible_batches_stay_serial(self):
        self.assertIsNone(read_batch.classify_homogeneous_category([("c1", "measure", {"operation": "stats"})]))
        self.assertIsNone(read_batch.classify_homogeneous_category([
            ("c1", "measure", {"operation": "scan"}),
            ("c2", "measure", {"operation": "stats"}),
        ]))
        self.assertIsNone(read_batch.classify_homogeneous_category([
            ("c1", "measure", {"operation": "stats", "image_id": "img-1"}),
            ("c2", "measure", {"operation": "stats"}),
        ]))
        self.assertIsNone(read_batch.classify_homogeneous_category([
            ("c1", "read_project_file", {"project_id": "p1", "path": "a.py"}),
            ("c2", "read_project_file", {"project_id": "p2", "path": "b.py"}),
        ]))
        self.assertIsNone(read_batch.classify_homogeneous_category([
            ("c1", "measure", {"operation": "stats"}),
            ("c2", "commit_result", {"result_id": "res-1"}),
        ]))
        self.assertEqual(read_batch.classify_homogeneous_category([
            ("c1", "measure", {"operation": "stats"}),
            ("c2", "measure", {"operation": "profile"}),
        ]), "measure")
        self.assertEqual(read_batch.classify_homogeneous_category([
            ("c1", "read_project_file", {"project_id": "p1", "path": "a.py"}),
            ("c2", "read_project_file", {"project_id": "p1", "path": "b.py", "start_line": 1, "end_line": 10}),
        ]), "read_project_file")

    def test_c4_pause_resume_stop_and_revoke_isolation(self):
        arr = np.ones((8, 8, 8), dtype=np.float64)
        snap = _make_snapshot(arr)
        ws = _FakeWorkspace("src-1", "page-1", revision="rev-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), snapshot=snap, workspace=ws, max_heavy=2)
            rt.set_read_batch_concurrency(measure=2)
            try:
                sess = rt.active_session()
                rt.set_session_target(sess.id, "src-1", "page-1")
                gate = threading.Event()
                calls = []
                real_compute = operations.compute_numeric_measurement

                def slow_compute(prepared, args, **kw):
                    calls.append(args.get("ranges", {}).get("E", [0])[0])
                    gate.wait(timeout=5.0)
                    return real_compute(prepared, args, **kw)

                replies = [
                    _tool_reply([
                        ("m1", "measure", {"page_id": "page-1", "operation": "stats", "ranges": {"E": [0, 2]}}),
                        ("m2", "measure", {"page_id": "page-1", "operation": "stats", "ranges": {"E": [1, 3]}}),
                    ]),
                    _final_reply("ok"),
                ]
                reqs = []

                def transport(settings, body, on_delta=None, cancel_token=None, **kw):
                    idx = len(reqs)
                    reqs.append(body)
                    return replies[min(idx, len(replies) - 1)]

                ctrl = ChatController(rt, sess.id, transport=transport)
                with mock.patch.object(operations, "compute_numeric_measurement", side_effect=slow_compute):
                    ctrl.send("pause test")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and ctrl.state != "waiting_background":
                        ctrl.tick()
                        time.sleep(0.005)
                    ctrl.pause()
                    gate.set()
                    time.sleep(0.05)
                    ctrl.tick()
                    # While paused: NO delivery/registration
                    self.assertEqual(len(rt._measure_results), 0)
                    # Revoke auth and restore -> old batch must STILL be discarded!
                    rt.set_authorization_level(AuthorizationLevel.ASK)
                    rt.set_authorization_level(AuthorizationLevel.AUTO)
                    ctrl.resume()
                    state = ctrl.wait_idle(timeout=5.0)
                    # Revoked auth stops the turn in explicit error state (red buoy) with zero registrations.
                    self.assertEqual(state, "error")
                    self.assertEqual(ctrl.last_error, "revoked")
                    self.assertEqual(len(rt._measure_results), 0)
                ctrl.close()
            finally:
                rt.close()

    def test_b4_external_project_modification_returns_content_changed(self):
        ws = _FakeWorkspace("src-1", "page-1")
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp), workspace=ws, max_heavy=2)
            rt.set_read_batch_concurrency(read_project_file=2)
            try:
                pdir = _make_project(rt, "demo_proj")
                sess = rt.create_session("author")
                sess.work_mode = "authoring"
                sess.project_id = "demo_proj"
                rt.sessions_store.save(sess)

                entered = threading.Event()
                release = threading.Event()
                real_read = rt.projects.read_file_raw_checked

                def mutate_mid_read(pid, path, *, ranged=False):
                    res = real_read(pid, path, ranged=ranged)
                    if path == "entry.py":
                        entered.set()
                        release.wait(timeout=5.0)
                        (pdir / "entry.py").write_text("# modified externally\n", encoding="utf-8")
                    return res

                reqs = []
                replies = [
                    _tool_reply([
                        ("e1", "read_project_file", {"project_id": "demo_proj", "path": "entry.py"}),
                        ("e2", "read_project_file", {"project_id": "demo_proj", "path": "crlf.txt"}),
                    ]),
                    _final_reply("done"),
                ]

                def transport(settings, body, on_delta=None, cancel_token=None, **kw):
                    idx = len(reqs)
                    reqs.append(body)
                    return replies[min(idx, len(replies) - 1)]

                ctrl = ChatController(rt, sess.id, transport=transport)
                with mock.patch.object(rt.projects, "read_file_raw_checked", side_effect=mutate_mid_read):
                    ctrl.send("read modified")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not entered.is_set():
                        ctrl.tick()
                        time.sleep(0.005)
                    release.set()
                    state = ctrl.wait_idle(timeout=5.0)
                    self.assertEqual(state, "idle")
                tool_msgs = [m for m in reqs[1]["messages"] if m.get("role") == "tool"]
                self.assertEqual(json.loads(tool_msgs[0]["content"])["error_code"], "content_changed")
                self.assertEqual(json.loads(tool_msgs[1]["content"])["error_code"], "content_changed")
                ctrl.close()
            finally:
                rt.close()

    def test_c6_job_runner_fair_round_robin_and_memory_budget(self):
        runner = JobRunner(max_heavy=1, max_memory_bytes=100 * 1024 * 1024)
        order = []
        g = threading.Event()
        h1 = runner.submit(lambda t, p: (order.append("A1"), g.wait(timeout=5.0)), kind="t", heavy=True, session_id="A")
        h2 = runner.submit(lambda t, p: order.append("A2"), kind="t", heavy=True, session_id="A")
        h3 = runner.submit(lambda t, p: order.append("B1"), kind="t", heavy=True, session_id="B")
        g.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(order) < 3:
            time.sleep(0.005)
        self.assertEqual(order[0], "A1")
        # B1 MUST run before A2 due to fair session round-robin!
        self.assertEqual(order[1], "B1")
        self.assertEqual(order[2], "A2")
        runner.drain()
        self.assertEqual(runner.stats()["running_heavy"], 0)
        runner.close()


if __name__ == "__main__":
    unittest.main()
