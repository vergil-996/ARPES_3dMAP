import unittest

from bandscope.agent.tasks import CANCELLED, RUNNING, SUCCEEDED, TIMED_OUT, TaskRegistry
from bandscope.agent.tools import Rejected


class TaskRegistryTests(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.registry = TaskRegistry(clock=lambda: self.now[0])

    def test_query_reports_progress_and_state(self):
        task = self.registry.start("t1", timeout=10)
        self.assertEqual(self.registry.active(), ("t1",))
        task.advance(0.25, "第一块")
        status = self.registry.query("t1")
        self.assertEqual((status["state"], status["progress"], status["note"]), (RUNNING, 0.25, "第一块"))
        self.assertTrue(task.finish(SUCCEEDED))
        self.assertEqual(self.registry.query("t1")["state"], SUCCEEDED)
        self.assertEqual(self.registry.active(), ())
        self.assertIsNone(self.registry.query("missing"))

    def test_a_stopped_task_refuses_its_late_result(self):
        task = self.registry.start("t2", timeout=10)
        self.assertTrue(self.registry.cancel("t2"))
        with self.assertRaisesRegex(Rejected, "task_stopped"):
            task.check()
        self.assertFalse(task.finish(SUCCEEDED))
        self.assertEqual(self.registry.query("t2")["state"], CANCELLED)
        self.assertFalse(self.registry.cancel("t2"))

    def test_timeout_is_reclaimed(self):
        task = self.registry.start("t3", timeout=5)
        self.now[0] = 6.0
        with self.assertRaisesRegex(Rejected, "task_timeout"):
            task.check()
        self.assertEqual(self.registry.reap(), ("t3",))
        self.assertEqual(self.registry.query("t3")["state"], TIMED_OUT)
        self.assertEqual(self.registry.query("t3")["error_code"], "task_timeout")
        self.assertEqual(self.registry.reap(), ())
        self.assertFalse(task.finish(SUCCEEDED))

    def test_duplicate_id_is_rejected(self):
        self.registry.start("t4", timeout=1)
        with self.assertRaises(ValueError):
            self.registry.start("t4", timeout=1)

    def test_stopping_the_grant_stops_only_running_tasks(self):
        done = self.registry.start("done", timeout=10)
        done.finish(SUCCEEDED)
        self.registry.start("running", timeout=10)
        self.assertEqual(self.registry.cancel_all(), ("running",))
        self.assertEqual(self.registry.query("done")["state"], SUCCEEDED)

    def test_progress_must_stay_within_bounds(self):
        task = self.registry.start("t5", timeout=10)
        for value in (-0.1, 1.1):
            with self.assertRaises(ValueError):
                task.advance(value)
        task.advance(1.0)
        self.assertEqual(task.progress, 1.0)


if __name__ == "__main__":
    unittest.main()
