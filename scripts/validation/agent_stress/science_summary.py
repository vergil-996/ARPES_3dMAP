"""Offline audit of selected real trials and independent controlled replays."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from .science_checks import grade


def read_json(path):
    return json.loads(path.read_text(encoding="utf8"))


def checks_for_traces(summary):
    data = summary["checks"]
    events = summary.get("disturbance") or {}
    refs = data.get("remeasured") or {}
    registered = {m.get("result_id") for m in data["measured"]}
    used = {key: sorted(registered.intersection(matches)) for key, matches in refs.items()}
    closed_at = events.get("close", {}).get("time")
    output_writes = [w for w in summary.get("writes") or []
                     if w["filename"].lower().endswith((".csv", ".png"))]
    legends = data.get("legend_checks", [])
    paired = [g for g in data["comparisons"] if len(g["curves"]) == 6 and g["source_ok"]]
    return dict(
        boxes=data["six_boxes"], integrals=data["six_integrals"], table=data["table_ok"],
        comparison=len(paired) == 1 and all(t["time_ok"] and t["linked_column"] for t in paired[0]["curves"]),
        legends=bool(legends) and all(not legend["covered"] for legend in legends),
        png=data["png"], extra_maps=data["extra_maps"], bound=data["binding"],
        changed_before_delivery=(events.get("switch", {}).get("delivered") is False
                                 and events.get("switch", {}).get("changed") is True),
        remeasured=sum(bool(v) for v in refs.values()), exact_repeats=sum(len(v) for v in refs.values()),
        replacement_ids_used=used,
        closed=events.get("close", {}).get("ok"), external_open=events.get("external_open"),
        files_after_close=([dict(file=w["filename"], after=w["time"] >= closed_at) for w in output_writes]
                           if closed_at is not None else None),
        control_unchanged=summary["control_unchanged"])


def checks_for_batches(summary):
    rows = summary["checks"]
    return dict(
        peaks=[i+1 for i, r in enumerate(rows) if r.get("peaks_valid")],
        drifts=[i+1 for i, r in enumerate(rows) if r.get("drift_valid")],
        corrected=[i+1 for i, r in enumerate(rows) if r.get("corrected")],
        unread=[i+1 for i, r in enumerate(rows) if not r["receipts"]],
        late=[r["late"] for r in rows if "late" in r], disturbance=summary["disturbance"])


def real_trial(root, directory, out):
    rel = directory.relative_to(root)
    path = directory / "report.json"
    report = read_json(path)
    detail = out / ("-".join(rel.parts) + ".json")
    result = grade(directory, save_to=detail)
    dialogs = report.get("dialogs", [report])
    requests = Counter(r.get("session", report.get("session")) for r in report["requests"])
    per_session = []
    for d in dialogs:
        answers = [i for i, e in enumerate(d["entries"]) if e.get("kind") == "assistant" and e.get("text")]
        actions = Counter(a.get("action") or ("source" if "sources" in a else "other") for a in d["ui"])
        per_session.append(dict(session=d["session"], http=requests[d["session"]], actions=len(d["ui"]),
                                ui_actions=actions, state=d["state"], assistant_entry=answers[-1] if answers else None))
    failed = Counter(e["result"].get("error_code") or "other" for d in dialogs
                     for e in d["entries"] if e.get("kind") == "tool" and not e["result"].get("ok"))
    audit = dict(report=path.relative_to(root).as_posix(), checks=detail.relative_to(root).as_posix(),
                 case=result["case"], branch=report.get("branch", report.get("order")), seed=report.get("seed"),
                 http=result["count"], model=result["model"], effort=result["effort"],
                 timeout=result["timeout"], http_finished=result["http_finished"], request_bytes=result["request_bytes"],
                 statuses=result["statuses"], finish_reasons=result["finish_reasons"], usage=result["usage"],
                 repeated_permissions=result["repeated_permissions"],
                 valid_live_events=result["valid_live_events"], actions=result["ui_actions"],
                 rejected_cards=result["declined_cards"], skipped_cards=result["skipped_cards"], errors=failed,
                 sessions=per_session, raw_unchanged=result["raw_unchanged"], elapsed=report["end"]-report["start"])
    if sum(s["http"] for s in per_session) != audit["http"]:
        audit["unattributed_http"] = audit["http"] - sum(s["http"] for s in per_session)
    if result["case"] == "02":
        evidence = checks_for_traces(result)
    elif result["case"] == "03":
        evidence = checks_for_batches(result)
    else:
        evidence = dict(result["checks"], control_unchanged=result["control_unchanged"])
    audit["evidence"] = evidence
    return audit


def replays(root, timing, mixed):
    first, second = read_json(root / timing), read_json(root / mixed)
    stale = first["02"]["stale_refs"]
    zeros = first["04"]["zero"]
    runs = second["04"]["mixed"]
    return dict(
        timing=timing, mixed=mixed, timing_sessions=first["sessions"], mixed_sessions=second["sessions"],
        expired_replaced=sum(
            len(t["expired"]) == 3 and not set(t["expired"]).intersection(t["after"])
            and len(set(t["before"]).intersection(t["after"])) == 3
            and len(set(t["registered"])) == 6 for t in stale),
        stale_rounds=len(stale), revoked_before_wait=len(first["03"]["revoke_before_wait"]),
        revoked_after_finish=len(first["03"]["revoke_after_finish"]),
        zero_choices=Counter(t["selected"] for t in zeros),
        stale_calibration=Counter(t["stale"] for t in zeros),
        orders=Counter(t["order"].split("-")[0] for t in runs),
        workers_awaiting_delivery=Counter(t["waiting_workers"] for t in runs),
        host_actions=sum(len(t["requests"]) for t in runs),
        offline_reference=second["wse_fixed_boxes"], success=first["ok"] and second["ok"])


def usage_totals(trials):
    """Aggregate only distinct trials and only count usage fields that were captured."""
    groups = {}
    for trial in trials:
        key = trial["model"], trial["effort"]
        totals = groups.setdefault(key, dict(
            model=key[0], effort=key[1], runs=0, sessions=0, requests=0, actions=0,
            timed_out=0, usage_observed=0, total_tokens=None))
        totals["runs"] += 1
        totals["sessions"] += len(trial["sessions"])
        totals["requests"] += trial["http"]
        totals["actions"] += trial["actions"]
        totals["timed_out"] += int(trial["timeout"])
        usage = trial["usage"]["total_tokens"]
        totals["usage_observed"] += usage["observed"]
        if usage["observed"]:
            totals["total_tokens"] = (totals["total_tokens"] or 0) + usage["sum"]
    return list(groups.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timing")
    parser.add_argument("--mixed")
    parser.add_argument("directories", nargs="+")
    options = parser.parse_args()
    base = options.root.resolve()
    out = (base / options.output).resolve()
    if out.exists() or not out.is_relative_to(base):
        parser.error("Use a new directory under the audit root")
    out.mkdir()
    result = {"real": [], "unverified": []}
    processed = set()
    for rel in options.directories:
        directory = (base / rel).resolve()
        if not directory.is_relative_to(base):
            parser.error("Use trials from the same audit root")
        if directory in processed:
            continue
        processed.add(directory)
        try:
            result["real"].append(real_trial(base, directory, out))
        except (ValueError, KeyError, TypeError, IndexError, OSError) as error:
            result["unverified"].append({"directory": rel, "error": str(error)[:300]})
    if options.timing and options.mixed:
        result["controlled"] = replays(base, options.timing, options.mixed)
    result["observed_usage"] = usage_totals(result["real"])
    (out / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    if result["unverified"]:
        raise RuntimeError(f"{len(result['unverified'])} trials need manual inspection")


if __name__ == "__main__":
    main()
