import json
import unittest
from unittest.mock import patch

from bandscope.agent.runs import (
    FAILED, NOT_EXECUTED, REPLAYED, SUCCEEDED, UNCERTAIN, RunLog, StepRecord, status_of,
)


def step(step_id="s1", **changes):
    values = dict(step_id=step_id, tool="export_1d", tool_version=1, params_digest="d" * 24,
                  target=("source", "page"), revision="r" * 24, scopes=("real", "write"),
                  grant_epoch=1, status=SUCCEEDED, executed=True, artifacts=(("file", "a.csv"),),
                  error_code="", started=1.0, ended=2.0)
    values.update(changes)
    return StepRecord(**values)


class RunLogTests(unittest.TestCase):
    def test_record_keeps_ids_digests_artifacts_and_failures(self):
        log = RunLog("run-1", goal="导出", catalog="c" * 16)
        log.grant(1, sources=["a"], has_directory=True, mode="auto", scopes=("real", "write"))
        log.record(step())
        log.record(step("s2", status=FAILED, executed=True, artifacts=(), error_code="file_exists"))
        record = log.describe()
        self.assertEqual(json.loads(json.dumps(record)), record)
        self.assertEqual((record["run_id"], record["goal"], record["catalog"]), ("run-1", "导出", "c" * 16))
        self.assertEqual(record["grants"], [{"epoch": 1, "sources": ["a"], "has_directory": True,
                                             "mode": "auto", "scopes": ["real", "write"]}])
        self.assertEqual([s["step_id"] for s in record["steps"]], ["s1", "s2"])
        self.assertEqual(record["steps"][0]["artifacts"], [{"kind": "file", "ref": "a.csv"}])
        self.assertEqual(record["steps"][1]["error_code"], "file_exists")
        self.assertEqual(log.steps(step_id="s2")[0].status, FAILED)
        self.assertEqual(log.steps(step_id="missing"), ())

    def test_host_step_ids_are_stable_and_unique(self):
        log = RunLog("run-7")
        self.assertEqual([log.next_step_id() for _ in range(3)],
                         ["run-7-0001", "run-7-0002", "run-7-0003"])

    def test_status_classes(self):
        self.assertEqual(status_of(True, True), SUCCEEDED)
        self.assertEqual(status_of(True, False), REPLAYED)
        self.assertEqual(status_of(False, False), NOT_EXECUTED)
        self.assertEqual(status_of(False, True), FAILED)
        self.assertEqual(status_of(False, None), UNCERTAIN)

    def test_record_is_bounded_and_counts_what_it_dropped(self):
        log = RunLog("run-2")
        with patch("bandscope.agent.runs.MAX_STEPS", 3):
            for index in range(5):
                log.record(step(f"s{index}"))
        self.assertEqual([s.step_id for s in log.steps()], ["s2", "s3", "s4"])
        self.assertEqual(log.describe()["dropped"], 2)

    def test_end_reason_is_kept(self):
        log = RunLog("run-3")
        self.assertEqual(log.describe()["ended"], "")
        log.end("revoked")
        self.assertEqual(log.describe()["ended"], "revoked")


if __name__ == "__main__":
    unittest.main()
