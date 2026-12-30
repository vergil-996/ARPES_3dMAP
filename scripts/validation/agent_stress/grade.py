"""Grade actual page readbacks and generated projects. No live service is needed."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

from .plugin_check import check_analysis, check_entry
from .live import valid_live_events
from .scenarios import scenario


def matches(values, expected):
    """Compare physical values and missing points separately (absolute tolerance 1e-6)."""
    if not isinstance(values, list) or len(values) != len(expected):
        return False
    for got, ref in zip(values, expected):
        if ref is None:
            if got is not None:
                return False
        elif type(got) not in (int, float) or not math.isclose(got, ref, rel_tol=0, abs_tol=1e-6):
            return False
    return True


def concurrency(events):
    """Half-open HTTP intervals. Ignore zero-length intervals, reject broken pairs."""
    points = []
    for event in events:
        start, end = event["start"], event.get("end")
        if end is None or end < start:
            raise ValueError("Incomplete request interval")
        if end > start:
            points.extend(((start, 1, event["task"]), (end, -1, event["task"])))
    last = peak = overlap = mixed = 0
    active = Counter()
    for instant, change, task in sorted(points):
        if len(active) > 1:
            overlap += instant - last
            if len({label[0] for label in active}) > 1:
                mixed += instant - last
        active[task] += change
        if not active[task]:
            del active[task]
        peak = max(peak, len(active))
        last = instant
    return dict(peak=peak, overlap_seconds=round(overlap, 4), mixed_seconds=round(mixed, 4))


def grade_one(folder, row, events):
    label = row["label"]
    index = int(label[1:])
    problem = scenario(index)
    requests = [e for e in events if e["task"] == label]
    ok_tools = {c["name"] for c in row["calls"] if c.get("ok")}
    tests = {
        "finished": row["state"] == "idle" and not row.get("timeout"),
        "model_effort": valid_live_events(requests),
    }
    first = requests[0] if requests else {}
    item = dict(label=label, title=problem["title"], elapsed=round(row["elapsed"], 3),
                model=first.get("model"), effort=first.get("effort"),
                requests=len(requests), bytes=sum(r["size"] for r in requests),
                tokens=row.get("session_tokens"), checks=tests,
                errors=[c.get("error") for c in row["calls"] if not c.get("ok")])
    if label.startswith("A"):
        results = row["results"]
        curve = results[0] if len(results) == 1 else {}
        tests.update(
            measured="measure" in ok_tools,
            created="create_result" in ok_tools,
            unique=len(results) == 1,
            parent=curve.get("parent") == row["page"],
            axis=curve.get("axis") == list(range(len(problem["expected"]))),
            values=matches(curve.get("values"), problem["expected"]),
        )
        item.update(expected=problem["expected"], actual=curve.get("values"))
    else:
        directory = folder / label
        cases = [scenario(index, v) for v in (0, 1, 2)]
        files = {}
        for name in ("entry.py", "plugin.json", "analysis.py"):
            path = directory / name
            if path.is_file():
                files[name] = path.read_bytes()
        entry = check_entry(files.get("entry.py", b"").decode("utf-8-sig"), row["project"] + ":analyze")
        result = check_analysis(files.get("analysis.py", b"").decode("utf-8-sig"),
                                [(c["data"], c["expected"]) for c in cases])
        manifest = json.loads(files.get("plugin.json", b"{}"))
        tests.update(written="write_project_file" in ok_tools, static=row["checked"],
                     checked_by_agent="check_project" in ok_tools,
                     id=manifest.get("id") == row["project"],
                     tool=manifest.get("contributes", {}).get("agent_tools") == [row["project"] + ":analyze"],
                     entry=entry["ok"], inputs=result["ok"])
        item["details"] = [entry["detail"], result["detail"]]
        item["files"] = {name: hashlib.sha256(b).hexdigest() for name, b in files.items()}
    item["passed"] = all(tests.values())
    return item


def grade(folders):
    trials, groups = {}, []
    for folder in folders:
        events = json.loads((folder / "requests.json").read_bytes())
        group = dict(name=folder.name, **concurrency(events))
        groups.append(group)
        labels = []
        for file in sorted(folder.glob("[AP][0-9][0-9].json")):
            row = json.loads(file.read_bytes())
            if file.stem != row["label"] or row["label"] in trials:
                raise ValueError("Mismatched or duplicate task in the same round")
            trials[row["label"]] = grade_one(folder, row, events)
            labels.append(row["label"])
        if not labels or set(e["task"] for e in events) - set(labels):
            raise ValueError("Unexpected request or empty group")
        group["labels"] = labels
    expected = {f"{kind}{i:02}" for i in range(1, 11) for kind in "AP"}
    return dict(passed=sum(t["passed"] for t in trials.values()), total=len(trials),
                missing=sorted(expected - trials.keys()), groups=groups, trials=trials)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = grade(args.folders)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
    for label, trial in sorted(report["trials"].items()):
        missed = [k for k, v in trial["checks"].items() if not v]
        print(label, trial["requests"], trial["elapsed"], "OK" if not missed else missed)
    print(report["passed"], "/", report["total"], "missing", report["missing"])
    return int(bool(report["missing"]) or report["passed"] < report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
