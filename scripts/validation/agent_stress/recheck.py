"""Cross-check both paths and optionally repeat only the disputed analyses once."""
import argparse
import json
from pathlib import Path

from .grade import grade, matches
from .live import run
from .scenarios import scenario


def disputed_frames(report, trials):
    """Require a working reviewed plugin. No plugin values or reference answers go to the model."""
    conflicts = {}
    for i in range(1, 11):
        label, peer = f"A{i:02}", f"P{i:02}"
        task = report["trials"][label]
        plugin = trials[peer]
        if not all(ok for check, ok in task["checks"].items() if check != "values"):
            raise ValueError(f"{label} requires a transport or page fix before numeric comparison")
        if not plugin["ok"] or not report["trials"][peer]["passed"]:
            raise ValueError(f"{peer} needs a successful project and trial")
        observed = task["actual"]
        computed = plugin["public_values"]
        if not matches(computed, scenario(i)["expected"]) or len(observed) != len(computed):
            raise ValueError(f"Invalid or mismatched sample grid for {label}")
        frames = [j for j, (x, y) in enumerate(zip(observed, computed)) if not matches([x], [y])]
        if frames:
            conflicts[label] = frames
    return conflicts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--trials", type=Path, required=True)
    parser.add_argument("--live", action="store_true", help="Allow one fresh model round for mismatches")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.report.read_bytes())
    conflicts = disputed_frames(report, json.loads(args.trials.read_bytes()))
    print("Conflicting frames:", conflicts)
    if not conflicts or not args.live:
        return int(bool(conflicts))
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    failure = run(sorted(conflicts), out, 300, review_frames=conflicts)
    results = grade([out])["trials"]
    ok = all(results[k]["passed"] for k in conflicts)
    summary = dict(original_passed=report["passed"], original_total=report["total"],
                   disputed=conflicts, reviews=results, resolved=ok and not failure)
    (out / "review.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not summary["resolved"])


if __name__ == "__main__":
    raise SystemExit(main())
