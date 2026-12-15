# -*- coding: utf-8 -*-
"""Window-level background job scheduler tests (no Qt, no experimental data)."""
from __future__ import annotations

import threading
import time
import unittest

from bandscope.agent.tools import Rejected
from bandscope.app.agent_jobs import (
    CANCELLED,
    FAILED,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    TIMED_OUT,
    CancelToken,
    JobCancelled,
    JobRunner,
)


def wait_for(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class JobRunnerTests(unittest.TestCase):
    def test_submit_success_result_only_available_after_drain_on_ui_thread(self):
        runner = JobRunner()
        seen = {}
        released = threading.Event()

        def work(token, progress):
            seen["thread"] = threading.current_thread()
            seen["token"] = token
            seen["cancelled_at_start"] = token.cancelled
            progress(0.5, "half")
            progress(2.5, "clamped")
            released.set()
            return {"value": 42}

        handle = runner.submit(
            work,
            kind="demo",
            timeout=10.0,
            session_id="s1",
            task_id="t1",
            batch_id="b1",
        )
        self.assertTrue(handle.id)
        self.assertIn(handle.state, (QUEUED, RUNNING))
        self.assertTrue(wait_for(lambda: handle.done()))
        self.assertTrue(released.is_set())
        self.assertEqual(handle.state, SUCCEEDED)
        # Worker finished, but the result belongs to the UI thread queue.
        self.assertIsNone(handle.result)
        self.assertEqual(handle.progress, 1.0)
        self.assertEqual(handle.message, "clamped")
        self.assertTrue(handle.done())
        self.assertGreaterEqual(handle.started_at, handle.created_at)
        self.assertGreaterEqual(handle.ended_at, handle.started_at)
        self.assertIs(seen["thread"], seen["thread"])
        self.assertTrue(seen["thread"].daemon)
        self.assertIsNot(seen["thread"], threading.main_thread())
        self.assertFalse(seen["cancelled_at_start"])
        self.assertIsInstance(handle.cancel_token, CancelToken)
        self.assertEqual(
            handle.snapshot(),
            {
                "id": handle.id,
                "session_id": "s1",
                "task_id": "t1",
                "batch_id": "b1",
                "kind": "demo",
                "heavy": False,
                "estimate_bytes": 0,
                "timeout": 10.0,
                "state": SUCCEEDED,
                "progress": 1.0,
                "message": "clamped",
                "error_code": "",
                "error_message": "",
                "created_at": handle.created_at,
                "started_at": handle.started_at,
                "ended_at": handle.ended_at,
                "delivered": False,
            },
        )
        delivered = runner.drain()
        self.assertEqual(delivered, [handle])
        self.assertEqual(handle.result, {"value": 42})
        self.assertIs(handle.take_result(), handle.result)
        self.assertTrue(handle.snapshot()["delivered"])
        self.assertEqual(runner.drain(), [])
        self.assertEqual(runner.get(handle.id), handle)
        self.assertEqual(runner.list(session_id="s1"), [handle])
        self.assertEqual(runner.list(task_id="t1"), [handle])
        self.assertEqual(runner.list(batch_id="b1"), [handle])
        self.assertEqual(runner.list(session_id="other"), [])
        self.assertEqual(runner.list(active_only=True), [])

    def test_failure_reports_code_message_and_exception_type(self):
        runner = JobRunner()

        def reject(token, progress):
            raise Rejected("test_failed", field="x")

        def crash(token, progress):
            raise ValueError("bad value")

        first = runner.submit(reject, kind="reject")
        second = runner.submit(crash, kind="crash")
        self.assertTrue(wait_for(lambda: first.done() and second.done()))
        self.assertEqual(first.state, FAILED)
        self.assertEqual(first.error_code, "test_failed")
        self.assertEqual(first.error_message, "test_failed")
        self.assertIsNone(first.result)
        self.assertEqual(second.state, FAILED)
        self.assertEqual(second.error_code, "ValueError")
        self.assertEqual(second.error_message, "bad value")
        delivered = runner.drain()
        self.assertCountEqual(delivered, [first, second])
        self.assertIsNone(first.result)
        self.assertIsNone(second.result)

    def test_cancel_during_run_discards_late_result_and_releases_slot(self):
        runner = JobRunner()
        started = threading.Event()
        release = threading.Event()
        token_seen = {}

        def late(token, progress):
            token_seen["token"] = token
            started.set()
            release.wait(3.0)
            return "late"

        handle = runner.submit(late, kind="slow", heavy=True)
        self.assertTrue(started.wait(3.0))
        self.assertTrue(handle.cancel())
        self.assertFalse(handle.cancel())
        self.assertEqual(handle.state, CANCELLED)
        self.assertEqual(handle.error_code, CANCELLED)
        self.assertTrue(handle.done())
        self.assertIsNone(handle.result)
        self.assertTrue(handle.cancel_token.cancelled)
        self.assertTrue(token_seen["token"].cancelled)
        with self.assertRaises(JobCancelled):
            token_seen["token"].raise_if_cancelled()
        # Running worker still holds the heavy slot while it unwinds.
        self.assertEqual(runner.stats()["running_heavy"], 1)
        release.set()
        self.assertTrue(wait_for(lambda: runner.stats()["running_heavy"] == 0))
        self.assertEqual(runner.drain(), [])
        self.assertIsNone(handle.result)
        self.assertEqual(handle.state, CANCELLED)

    def test_cancel_token_raise_stops_worker_and_marks_cancelled(self):
        runner = JobRunner()
        started = threading.Event()
        stopped = threading.Event()

        def loop(token, progress):
            started.set()
            try:
                while True:
                    token.raise_if_cancelled()
                    time.sleep(0.005)
            finally:
                stopped.set()

        handle = runner.submit(loop, kind="loop")
        self.assertTrue(started.wait(3.0))
        self.assertTrue(handle.cancel())
        self.assertTrue(stopped.wait(3.0))
        self.assertTrue(wait_for(lambda: handle.state == CANCELLED and handle.ended_at is not None))
        self.assertEqual(runner.drain(), [])

    def test_cancel_queued_job_never_runs(self):
        runner = JobRunner(max_heavy=1)
        started = threading.Event()
        release = threading.Event()
        called = []

        def blocker(token, progress):
            started.set()
            release.wait(3.0)
            return "done"

        def queued(token, progress):
            called.append(True)
            return "should not run"

        first = runner.submit(blocker, kind="blocker", heavy=True)
        self.assertTrue(started.wait(3.0))
        second = runner.submit(queued, kind="queued", heavy=True)
        self.assertEqual(second.state, QUEUED)
        self.assertEqual(runner.pending_count(), 1)
        self.assertTrue(second.cancel())
        self.assertEqual(second.state, CANCELLED)
        self.assertTrue(second.cancel_token.cancelled)
        self.assertEqual(runner.pending_count(), 0)
        release.set()
        self.assertTrue(wait_for(lambda: first.done()))
        self.assertEqual(called, [])
        self.assertEqual(runner.drain(), [first])
        self.assertEqual(first.result, "done")
        self.assertEqual(second.state, CANCELLED)

    def test_timeout_reap_and_late_result_discarded(self):
        now = [100.0]
        runner = JobRunner(clock=lambda: now[0])
        started = threading.Event()
        release = threading.Event()

        def worker(token, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = runner.submit(worker, kind="slow", timeout=5.0, heavy=True)
        self.assertTrue(started.wait(3.0))
        now[0] = 104.0
        self.assertEqual(runner.reap(), [])
        self.assertEqual(handle.state, RUNNING)
        now[0] = 106.0
        self.assertEqual(runner.reap(), [handle])
        self.assertEqual(handle.state, TIMED_OUT)
        self.assertEqual(handle.error_code, TIMED_OUT)
        self.assertTrue(handle.done())
        self.assertTrue(handle.cancel_token.cancelled)
        self.assertEqual(runner.reap(), [])
        release.set()
        self.assertTrue(wait_for(lambda: runner.stats()["running_heavy"] == 0))
        self.assertEqual(runner.drain(), [])
        self.assertIsNone(handle.result)
        self.assertEqual(handle.state, TIMED_OUT)

    def test_timeout_starts_when_queued_job_begins_running(self):
        now = [200.0]
        runner = JobRunner(max_heavy=1, clock=lambda: now[0])
        block_started = threading.Event()
        block_release = threading.Event()
        second_started = threading.Event()
        second_release = threading.Event()

        def blocker(token, progress):
            block_started.set()
            block_release.wait(3.0)
            return "first"

        def second(token, progress):
            second_started.set()
            second_release.wait(3.0)
            return "second"

        first = runner.submit(blocker, kind="blocker", heavy=True)
        self.assertTrue(block_started.wait(3.0))
        queued = runner.submit(second, kind="second", heavy=True, timeout=5.0)
        self.assertEqual(queued.state, QUEUED)
        now[0] = 210.0
        self.assertEqual(runner.reap(), [])
        self.assertEqual(queued.state, QUEUED)
        self.assertIsNone(queued.started_at)
        block_release.set()
        self.assertTrue(second_started.wait(3.0))
        self.assertEqual(queued.started_at, 210.0)
        now[0] = 214.0
        self.assertEqual(runner.reap(), [])
        now[0] = 216.0
        self.assertEqual(runner.reap(), [queued])
        self.assertEqual(queued.state, TIMED_OUT)
        second_release.set()
        self.assertTrue(wait_for(lambda: runner.stats()["running_heavy"] == 0))
        self.assertEqual(runner.drain(), [first])
        self.assertEqual(first.result, "first")

    def test_cancel_session_does_not_touch_other_sessions(self):
        runner = JobRunner()
        s1_started = threading.Event()
        s1_release = threading.Event()
        s2_started = threading.Event()
        s2_release = threading.Event()

        def make(started, release, result):
            def work(token, progress):
                started.set()
                release.wait(3.0)
                return result
            return work

        h1 = runner.submit(make(s1_started, s1_release, "a"), kind="k", session_id="s1")
        h2 = runner.submit(make(s2_started, s2_release, "b"), kind="k", session_id="s2")
        self.assertTrue(s1_started.wait(3.0) and s2_started.wait(3.0))
        cancelled = runner.cancel_session("s1")
        self.assertEqual(cancelled, [h1])
        self.assertEqual(h1.state, CANCELLED)
        self.assertEqual(h2.state, RUNNING)
        s1_release.set()
        s2_release.set()
        self.assertTrue(wait_for(lambda: h2.done()))
        delivered = runner.drain()
        self.assertEqual(delivered, [h2])
        self.assertEqual(h2.result, "b")
        self.assertIsNone(h1.result)
        self.assertEqual(h2.state, SUCCEEDED)

    def test_heavy_concurrency_limit_queues_only_extra_heavy_jobs(self):
        runner = JobRunner(max_heavy=2)
        gates = [threading.Event() for _ in range(3)]
        starts = [threading.Event() for _ in range(3)]
        active = {"now": 0, "max": 0}
        guard = threading.Lock()

        def heavy(index):
            def work(token, progress):
                with guard:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                starts[index].set()
                gates[index].wait(3.0)
                with guard:
                    active["now"] -= 1
                return index
            return work

        first = runner.submit(heavy(0), kind="heavy", heavy=True)
        second = runner.submit(heavy(1), kind="heavy", heavy=True)
        self.assertTrue(starts[0].wait(3.0) and starts[1].wait(3.0))
        third = runner.submit(heavy(2), kind="heavy", heavy=True)
        self.assertEqual(third.state, QUEUED)
        light_started = threading.Event()
        light = runner.submit(
            lambda token, progress: (light_started.set(), "light")[1], kind="light"
        )
        self.assertTrue(light_started.wait(3.0))
        self.assertTrue(wait_for(lambda: light.done()))
        self.assertEqual(third.state, QUEUED)
        gates[0].set()
        self.assertTrue(starts[2].wait(3.0))
        self.assertLessEqual(active["max"], 2)
        gates[1].set()
        gates[2].set()
        self.assertTrue(wait_for(lambda: first.done() and second.done() and third.done()))
        delivered = runner.drain()
        self.assertCountEqual(delivered, [first, second, third, light])
        self.assertEqual({first.result, second.result, third.result, light.result}, {0, 1, 2, "light"})
        self.assertLessEqual(active["max"], 2)

    def test_memory_estimate_queues_only_jobs_that_would_exceed_limit(self):
        runner = JobRunner(max_heavy=4, max_memory_bytes=1000)
        a_started = threading.Event()
        a_release = threading.Event()
        b_started = threading.Event()
        b_release = threading.Event()
        d_started = threading.Event()
        d_release = threading.Event()

        def gate(started, release, value):
            def work(token, progress):
                started.set()
                release.wait(3.0)
                return value
            return work

        big_a = runner.submit(gate(a_started, a_release, "a"), kind="mem", estimate_bytes=600)
        self.assertTrue(a_started.wait(3.0))
        big_b = runner.submit(gate(b_started, b_release, "b"), kind="mem", estimate_bytes=600)
        self.assertEqual(big_b.state, QUEUED)
        mid_d = runner.submit(gate(d_started, d_release, "d"), kind="mem", estimate_bytes=300)
        self.assertTrue(d_started.wait(3.0))
        self.assertEqual(mid_d.state, RUNNING)
        light_done = threading.Event()
        light = runner.submit(
            lambda token, progress: (light_done.set(), "light")[1],
            kind="light", estimate_bytes=0, session_id="other",
        )
        self.assertTrue(light_done.wait(3.0))
        self.assertTrue(wait_for(lambda: light.done()))
        self.assertTrue(wait_for(lambda: runner.drain() == [light]))
        self.assertEqual(light.result, "light")
        # Releasing D frees 300 bytes; A still holds 600, so B must stay queued.
        d_release.set()
        self.assertTrue(wait_for(lambda: runner.stats()["running_bytes"] == 600))
        self.assertEqual(big_b.state, QUEUED)
        a_release.set()
        self.assertTrue(b_started.wait(3.0))
        self.assertEqual(big_b.state, RUNNING)
        b_release.set()
        self.assertTrue(wait_for(lambda: big_a.done() and big_b.done()))
        delivered = runner.drain()
        self.assertCountEqual(delivered, [big_a, big_b, mid_d])
        self.assertEqual({big_a.result, big_b.result, mid_d.result}, {"a", "b", "d"})

    def test_cancel_all_and_close(self):
        runner = JobRunner(max_heavy=1)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocker(token, progress):
            started.set()
            release.wait(3.0)
            finished.set()
            return "done"

        first = runner.submit(blocker, kind="blocker", heavy=True, session_id="s1")
        self.assertTrue(started.wait(3.0))
        second = runner.submit(lambda t, p: "never", kind="queued", heavy=True, session_id="s2")
        cancelled = runner.cancel_all()
        self.assertCountEqual(cancelled, [first, second])
        self.assertEqual(first.state, CANCELLED)
        self.assertEqual(second.state, CANCELLED)
        release.set()
        self.assertTrue(finished.wait(3.0))
        self.assertTrue(wait_for(lambda: runner.stats()["running_heavy"] == 0))
        self.assertEqual(runner.drain(), [])
        self.assertEqual(runner.cancel_all(), [])
        runner.close()
        with self.assertRaises(RuntimeError):
            runner.submit(lambda t, p: None, kind="late")

    def test_cancel_token_normalisation(self):
        token = CancelToken()
        self.assertFalse(token.cancelled)
        self.assertFalse(token())
        token.cancel()
        self.assertTrue(token.cancelled)
        self.assertTrue(token.is_set())
        with self.assertRaises(JobCancelled):
            token.raise_if_cancelled()


if __name__ == "__main__":
    unittest.main()
