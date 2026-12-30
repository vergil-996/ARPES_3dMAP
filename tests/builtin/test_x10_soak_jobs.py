"""Budget boundaries and stop/finish races in the window job scheduler."""
import threading
import time
import unittest

from bandscope.builtin.agent.jobs import JobRunner
from scripts.validation.agent_stress.soak import wait_until
from scripts.validation.agent_stress.soak_host import first_request_observations


class DeadlineTests(unittest.TestCase):
    def test_early_wakeup_rechecks_the_clock_without_relaxing_the_deadline(self):
        now=[83538.625]
        sleeps=[]
        wakes=iter((83557.296,83557.296,83557.312))
        def wake_early(requested_seconds):
            sleeps.append(requested_seconds)
            now[0]=next(wakes)
        wait_until(83557.312,read_clock=lambda:now[0],sleep=wake_early)
        self.assertGreaterEqual(now[0],83557.312)
        self.assertEqual(len(sleeps),3)
        self.assertAlmostEqual(sleeps[0],18.687)
        self.assertAlmostEqual(sleeps[1],.016)
        self.assertAlmostEqual(sleeps[2],.016)

    def test_a_missed_deadline_never_sleeps(self):
        wait_until(10,read_clock=lambda:11,sleep=self.fail)


class FirstRequestTests(unittest.TestCase):
    def test_later_requests_touching_boundaries_and_missing_closes_do_not_inflate_overlap(self):
        rows=[{"session":name} for name in ("a","b","c","d","e")]
        def request(sid,start,end):
            return dict(session=sid,start=start,end=end,worker=1,model="local",effort="high",size=128)
        events=[request("b",7,10),request("a",1,3),request("b",2,4),request("c",4,6),
                request("d",5,8),request("e",2,0),request("e",4,6),request("other",1,9)]
        result=first_request_observations(rows,events)
        self.assertEqual(result,dict(first_peak=2,first_complete=4,first_overlapping=4))
        self.assertEqual(rows[1]["first_http"]["peers"],["a"])
        self.assertEqual(rows[2]["first_http"]["peers"],["d"])
        self.assertIsNone(rows[4]["first_http"])

    def test_consecutive_requests_do_not_count_as_overlap(self):
        rows=[{"session":str(n)} for n in range(32)]
        events=[dict(session=str(n),start=n,end=n+1,worker=22,model="local",effort="high",size=128)
                for n in range(32)]
        result=first_request_observations(rows,events)
        self.assertEqual(result,dict(first_peak=1,first_complete=32,first_overlapping=0))


class WindowAdmissionTests(unittest.TestCase):
    def wait_for(self, condition):
        end = time.monotonic() + 3
        while not condition():
            if time.monotonic() > end:
                self.fail("A worker failed to reach the expected state")
            time.sleep(.001)

    def scenario(self, budget, first, second, overlap, *, timeout=False):
        now = [10.]
        jobs = JobRunner(max_memory_bytes=budget, max_heavy=2, clock=lambda: now[0])
        start_a, release_a = threading.Event(), threading.Event()
        start_b, release_b = threading.Event(), threading.Event()
        light = threading.Event()
        def hold(start, release):
            def work(token, progress):
                start.set()
                if not release.wait(5):
                    raise TimeoutError("Worker was never released")
                return 42
            return work
        try:
            a = jobs.submit(hold(start_a,release_a), kind="analysis", heavy=True,
                            estimate_bytes=first, timeout=1, session_id="A")
            self.assertTrue(start_a.wait(2))
            b = jobs.submit(hold(start_b,release_b), kind="export", heavy=True,
                            estimate_bytes=second, session_id="B")
            if overlap:
                self.assertTrue(start_b.wait(2))
            self.assertEqual(b.state,"running" if overlap else "queued")
            if timeout:
                now[0]+=2
                self.assertEqual(jobs.reap(), [a])
            else:
                self.assertTrue(a.cancel())
            # The cancelled callable is still on the stack and owns its slot.
            self.assertEqual(jobs.stats()["running_bytes"], first+(second if overlap else 0))
            self.assertEqual(jobs.stats()["running_heavy"], 2 if overlap else 1)
            self.assertEqual(start_b.is_set(),overlap)
            quick = jobs.submit(lambda *_: light.set(), kind="query", session_id="C")
            self.assertTrue(light.wait(2))
            self.assertEqual(start_b.is_set(),overlap)
            release_a.set()
            self.assertTrue(start_b.wait(2))
            release_b.set()
            self.wait_for(lambda: not jobs.stats()["running_heavy"] and quick.done())
            self.assertEqual(set(jobs.drain()), {b,quick})
            self.assertEqual(b.result,42)
            self.assertIsNone(a.result)
            self.assertEqual(a.state,"timed_out" if timeout else "cancelled")
            for key in ("pending","running","running_heavy","pending_bytes","running_bytes","undelivered_bytes"):
                self.assertEqual(jobs.stats()[key],0,key)
        finally:
            release_a.set()
            release_b.set()
            jobs.close()

    def test_two_equal_jobs_at_exact_and_adjacent_limits(self):
        for budget in (512,511,255):
            with self.subTest(budget=budget):
                self.scenario(budget,256,256,budget>=512)

    def test_oversized_job_excludes_an_unestimated_heavy_export_in_both_orders(self):
        for first,second in ((0,256),(256,0)):
            for timeout in (False,True):
                with self.subTest(first=first,second=second,timeout=timeout):
                    self.scenario(255,first,second,False,timeout=timeout)

    def test_regular_job_and_unestimated_export_can_overlap(self):
        self.scenario(256,256,0,True)

    def test_discarded_last_result_releases_undelivered_bytes_without_another_tick(self):
        jobs = JobRunner()
        self.addCleanup(jobs.close)
        completed = jobs.submit(lambda *_: object(), kind="read", heavy=True, estimate_bytes=128)
        self.wait_for(completed.done)
        self.assertEqual(jobs.stats()["undelivered_bytes"],128)
        completed.clear_payload()
        self.assertEqual(jobs.stats()["undelivered_bytes"],0)
        self.assertFalse(completed.delivered)
        self.assertEqual(jobs.drain(),[])
        self.assertIsNone(completed.result)
