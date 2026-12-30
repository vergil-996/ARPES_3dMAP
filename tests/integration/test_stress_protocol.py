"""The opt-in live test must grade artifacts and observed overlap, not claims of success."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.validation.agent_stress.grade import concurrency, grade, matches
from scripts.validation.agent_stress.recheck import disputed_frames
from scripts.validation.agent_stress.scenarios import scenario
from scripts.validation.agent_stress.trial import stage_reviewed


class AgentStressProtocolTests(unittest.TestCase):
    def test_concurrency_counts_distinct_tasks_and_half_open_windows(self):
        def event(task, start, end):
            return {"task": task, "start": start, "end": end}

        result = concurrency([event("A01", 0, 3), event("P01", 2, 5),
                              event("A01", 1, 2.5), event("P02", 3, 5)])
        self.assertEqual(result, {"peak": 2, "overlap_seconds": 3, "mixed_seconds": 1})
        with self.assertRaises(ValueError):
            concurrency([event("A01", 1, None)])

    def test_missing_and_finite_are_not_interchangeable(self):
        self.assertTrue(matches([1, None, 2.00000001], [1, None, 2]))
        for invalid in [[True, None, 2], [1, 0, 2], [1, None], [1, None, float("inf")]]:
            self.assertFalse(matches(invalid, [1, None, 2]))

    def test_cross_check_only_exposes_frame_indices_and_requires_working_peer(self):
        results, peers = {}, {}
        for i in range(1, 11):
            sample = scenario(i)["expected"]
            results[f"A{i:02}"] = {"actual": sample.copy(), "checks": {"parent": True}}
            results[f"P{i:02}"] = {"passed": True}
            peers[f"P{i:02}"] = {"ok": True, "public_values": sample.copy()}
        report = {"trials": results}
        self.assertFalse(disputed_frames(report, peers))
        results["A01"]["actual"][0] = 1.25
        results["A01"]["actual"][2] = 0
        self.assertEqual(disputed_frames(report, peers), {"A01": [0, 2]})
        results["A01"]["checks"]["parent"] = False
        with self.assertRaises(ValueError):
            disputed_frames(report, peers)
        results["A01"]["checks"]["parent"] = True
        peers["P01"]["ok"] = False
        with self.assertRaises(ValueError):
            disputed_frames(report, peers)

    def test_grade_rejects_phantom_success_duplicate_and_wrong_target(self):
        case = scenario(1)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            row = {"label": "A01", "state": "idle", "page": "home", "title": case["title"],
                   "calls": [{"name": tool, "ok": True} for tool in ("measure", "create_result")],
                   "elapsed": 1, "results": []}
            result = {"values": case["expected"], "axis": list(range(len(case["expected"]))), "parent": "home"}
            request = dict(start=1, end=2, task="A01", model="deepseek-flash", effort="high", size=100)
            for pages, live, valid in [
                ([], True, False), ([result], False, False), ([result] * 2, True, False),
                ([dict(result, parent="elsewhere")], True, False), ([result], True, True),
            ]:
                (root / "A01.json").write_text(json.dumps(dict(row, results=pages)), encoding="utf8")
                (root / "requests.json").write_text(json.dumps([request] if live else []), encoding="utf8")
                report = grade([root])
                self.assertEqual(report["passed"], int(valid))
                self.assertEqual(len(report["missing"]), 19)
            # HTTP timings alone cannot certify the provider or its effort.
            m4 = dict(request, model="MiniMax-M4", effort="max")
            for events, valid in (
                ([{k: v for k, v in request.items() if k != "model"}], False),
                ([{k: v for k, v in m4.items() if k != "effort"}], False),
                ([dict(m4, effort="high")], False), ([dict(request, effort="max")], False),
                ([request, m4], False), ([m4], True),
            ):
                (root / "requests.json").write_text(json.dumps(events), encoding="utf8")
                report = grade([root])
                self.assertEqual(report["trials"]["A01"]["checks"]["model_effort"], valid)
                self.assertEqual(report["passed"], int(valid))
            with self.assertRaises(ValueError):
                grade([root, root])

    def test_only_exact_reviewed_files_with_manual_scope_can_be_staged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "P01"
            src.mkdir()
            manifest = dict(id="stress_p01", entry_point="entry:Plugin",
                            action_access={"version": 1, "actions": {}},
                            contributes={"agent_tools": ["stress_p01:analyze"], "ui_slots": []})
            (src / "plugin.json").write_text(json.dumps(manifest), encoding="utf8")
            for name in ("analysis.py", "entry.py", "unreviewed.py"):
                (src / name).write_text("raise AssertionError()", encoding="utf8")

            def hashes():
                return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in src.iterdir() if p.name != "unreviewed.py"}

            review = {"ok": True, "files": hashes()}
            stage_reviewed(src, root / "accepted", review)
            self.assertEqual({p.name for p in (root / "accepted").iterdir()}, set(review["files"]))
            (src / "entry.py").write_text("changed", encoding="utf8")
            with self.assertRaises(ValueError):
                stage_reviewed(src, root / "altered", review)
            manifest["action_access"]["actions"]["stress_p01:analyze"] = "external"
            (src / "plugin.json").write_text(json.dumps(manifest), encoding="utf8")
            with self.assertRaises(ValueError):
                stage_reviewed(src, root / "escalated", {"ok": True, "files": hashes()})
            manifest["action_access"]["actions"] = {}
            manifest["contributes"]["ui_slots"] = ["sidebar.right.cards"]
            (src / "plugin.json").write_text(json.dumps(manifest), encoding="utf8")
            with self.assertRaises(ValueError):
                stage_reviewed(src, root / "extra", {"ok": True, "files": hashes()})
