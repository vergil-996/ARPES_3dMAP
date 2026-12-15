import unittest

from bandscope.agent.task_state import (
    BLOCKED, BLOCKED_CRITERION, CRITERION_STATES, DONE, FAILED, PASSED, PAUSED, PENDING,
    PREPARING, RUNNING, STATES, STOPPED, TRANSITIONS, WAITING_ANSWER, WAITING_BACKGROUND,
    WAITING_PERMISSION, WAITING_PLAN, Criterion, TaskRecord, is_progress, transition,
)


class StateTests(unittest.TestCase):
    def test_ten_states_and_labels(self):
        self.assertEqual(len(STATES), 10)
        self.assertEqual(len(set(STATES)), 10)
        for state in (PREPARING, RUNNING, WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN,
                      WAITING_BACKGROUND, PAUSED, BLOCKED, DONE, STOPPED):
            self.assertIn(state, STATES)
            self.assertIn(state, TRANSITIONS)

    def test_transition_updates_state_and_reason(self):
        record = TaskRecord(goal="g", state=PREPARING)
        transition(record, RUNNING, "start")
        self.assertEqual((record.state, record.reason), (RUNNING, "start"))
        transition(record, WAITING_PLAN)
        transition(record, RUNNING)
        transition(record, DONE, "all passed")
        self.assertEqual((record.state, record.reason), (DONE, "all passed"))

    def test_same_state_is_a_noop(self):
        record = TaskRecord(state=RUNNING)
        self.assertIs(transition(record, RUNNING), record)
        self.assertEqual(record.state, RUNNING)

    def test_illegal_transitions_raise_value_error(self):
        record = TaskRecord(state=PREPARING)
        with self.assertRaises(ValueError):
            transition(record, DONE)
        record.state = DONE
        for state in STATES:
            if state != DONE:
                with self.assertRaises(ValueError):
                    transition(record, state)
        record.state = STOPPED
        with self.assertRaises(ValueError):
            transition(record, RUNNING)
        with self.assertRaises(ValueError):
            transition(TaskRecord(), "nonsense")
        with self.assertRaises(TypeError):
            transition({}, RUNNING)

    def test_waiting_states_resume(self):
        for waiting in (WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN, WAITING_BACKGROUND):
            record = TaskRecord(state=RUNNING)
            transition(record, waiting)
            transition(record, RUNNING)
            self.assertEqual(record.state, RUNNING)


class RecordTests(unittest.TestCase):
    def test_criterion_round_trip(self):
        criterion = Criterion("c1", "帧数正确", PASSED, "frame_count=10")
        self.assertEqual(Criterion.from_dict(criterion.to_dict()).to_dict(), criterion.to_dict())
        self.assertIsNone(Criterion.from_dict({"id": "x"}))
        self.assertIsNone(Criterion.from_dict("bad"))
        self.assertEqual(Criterion.from_dict({"id": "a", "text": "b", "state": "bad"}).state, PENDING)
        self.assertEqual(Criterion.from_dict({"id": "a", "text": "b", "evidence": ["r1", "r2"]}).evidence,
                         "r1；r2")

    def test_record_round_trip_with_all_fields(self):
        record = TaskRecord(
            session_id="s" * 32, work_mode="authoring", builtin="goal",
            skills=["skill-a", "skill-b"], goal="做出插件", constraints=["不用数据"],
            decisions=[{"id": "d1", "text": "用背景扣除"}],
            criteria=[Criterion("c1", "加载成功", PENDING, ""),
                      Criterion("c2", "测试通过", PASSED, "test receipt")],
            steps=[{"id": "s1", "text": "写代码", "milestone": True, "state": "done"}],
            evidence=[{"kind": "result", "ref": "r1"}],
            usage={"tokens": 100, "requests": 2}, pending=["等用户回答"], errors=["old error"],
            background={"t1": {"state": "running", "progress": 0.5}},
            state=WAITING_ANSWER, segments=2, no_progress=1, reason="need answer",
        )
        data = record.to_dict()
        again = TaskRecord.from_dict(data)
        self.assertEqual(again.to_dict(), data)
        self.assertIsInstance(again.criteria[0], Criterion)
        self.assertEqual(again.criteria[1].state, PASSED)

    def test_old_record_with_missing_fields_loads(self):
        record = TaskRecord.from_dict({"goal": "旧目标"})
        self.assertEqual(record.goal, "旧目标")
        self.assertEqual(record.state, PREPARING)
        self.assertEqual(record.work_mode, "analysis")
        self.assertIsNone(record.builtin)
        self.assertEqual((record.criteria, record.steps, record.evidence, record.pending), ([], [], [], []))
        self.assertEqual((record.segments, record.no_progress), (0, 0))
        self.assertTrue(record.id)
        self.assertGreater(record.created, 0)
        bad = TaskRecord.from_dict({"state": "bogus", "work_mode": "x", "builtin": "plan2",
                                    "criteria": [{"id": "c", "text": "t", "state": FAILED}],
                                    "segments": -1, "no_progress": True, "created": float("nan"),
                                    "unknown": 1})
        self.assertEqual((bad.state, bad.work_mode, bad.builtin), (PREPARING, "analysis", None))
        self.assertEqual(bad.criteria[0].state, FAILED)
        self.assertEqual((bad.segments, bad.no_progress), (0, 0))
        with self.assertRaises(ValueError):
            TaskRecord.from_dict(["not", "a", "dict"])

    def test_criterion_states_are_stable(self):
        self.assertEqual(CRITERION_STATES, (PENDING, PASSED, FAILED, BLOCKED_CRITERION))


class ProgressTests(unittest.TestCase):
    def base(self, **changes):
        record = TaskRecord(goal="g", criteria=[Criterion("c1", "条件一", PENDING, "")])
        for key, value in changes.items():
            setattr(record, key, value)
        return record

    def test_new_verifiable_result_is_progress(self):
        before = self.base(evidence=[{"kind": "result", "ref": "r1"}])
        after = self.base(evidence=[{"kind": "result", "ref": "r1"},
                                    {"kind": "result", "ref": "r2"}])
        self.assertTrue(is_progress(before, after))

    def test_repeated_summary_and_new_request_id_are_not_progress(self):
        before = self.base(evidence=[{"kind": "result", "ref": "r1", "request_id": "req1"}],
                           usage={"tokens": 10, "request_id": "req1"})
        after = self.base(evidence=[{"kind": "result", "ref": "r1", "request_id": "req2"},
                                    {"kind": "summary", "text": "完成"}],
                          usage={"tokens": 20, "request_id": "req2"},
                          goal="又说了一遍完成")
        self.assertFalse(is_progress(before, after))

    def test_completed_check_is_progress(self):
        before = self.base()
        after = self.base(criteria=[Criterion("c1", "条件一", PASSED, "verified")])
        self.assertTrue(is_progress(before, after))
        same = self.base(criteria=[Criterion("c1", "条件一", PASSED, "verified")])
        self.assertFalse(is_progress(after, same))
        added = self.base(criteria=[Criterion("c1", "条件一", PENDING, ""),
                                    Criterion("c2", "条件二", PASSED, "ok")])
        self.assertTrue(is_progress(before, added))

    def test_cleared_known_error_is_progress(self):
        before = self.base(errors=[{"error_code": "stale_target", "request_id": "r1"}])
        after = self.base(errors=[])
        self.assertTrue(is_progress(before, after))
        requery = self.base(errors=[{"error_code": "stale_target", "request_id": "r2"}])
        self.assertFalse(is_progress(before, requery))
        pending_error = self.base(pending=[{"kind": "error", "error_code": "timeout"}])
        self.assertTrue(is_progress(pending_error, self.base(pending=[])))
        new_error = self.base(errors=[{"error_code": "other"}])
        self.assertFalse(is_progress(self.base(), new_error))

    def test_background_progress_only_when_really_advanced(self):
        running = self.base(background={"t1": {"state": "running", "progress": 1}})
        advanced = self.base(background={"t1": {"state": "running", "progress": 2}})
        self.assertTrue(is_progress(running, advanced))
        requery = self.base(background={"t1": {"state": "running", "progress": 1,
                                               "request_id": "other", "checked": 9}})
        self.assertFalse(is_progress(running, requery))
        self.assertFalse(is_progress(self.base(),
                                     self.base(background={"t1": {"state": "queued", "progress": 0}})))
        self.assertTrue(is_progress(self.base(),
                                    self.base(background={"t1": {"state": "done", "progress": 0}})))
        result = self.base(background={"t1": {"state": "running", "progress": 1, "result": "r"}})
        self.assertTrue(is_progress(running, result))

    def test_dict_inputs_and_no_change(self):
        before = self.base(criteria=[Criterion("c1", "条件一", PENDING, "")])
        self.assertFalse(is_progress(before.to_dict(), before.to_dict()))
        after = self.base(criteria=[Criterion("c1", "条件一", PASSED, "r")])
        self.assertTrue(is_progress(before.to_dict(), after.to_dict()))


if __name__ == "__main__":
    unittest.main()
