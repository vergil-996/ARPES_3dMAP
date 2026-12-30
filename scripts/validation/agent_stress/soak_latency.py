"""Replay one heavy slot and separate event-loop time, UI gestures and waiting."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import gc
from pathlib import Path
import threading
import time
from unittest.mock import patch

from . import soak
from .soak_host import dump, ensure_disposable
from .soak_summary import distribution


def replay(out, *, seed, slot=224, cold=False, reverse_order=False, yield_gestures=False):
    """Drive the same slot with the same 22 s hold and 26 s monitor."""
    from PyQt5.QtCore import QTimer, Qt

    plan = soak.schedule(slot, seed)
    plan["cold"] = cold
    if reverse_order:
        plan["reverse"] = not plan["reverse"]
    ticks, spans = [], []
    now = time.perf_counter
    main = threading.get_ident()
    target=time.monotonic()
    with soak.round_host(plan) as h, ExitStack() as instruments:
        timer = QTimer()
        timer.setTimerType(Qt.PreciseTimer)
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(now()))
        timer.start()
        instruments.callback(timer.stop)

        def watch(obj, method, *, label=None):
            original = getattr(obj, method)

            def timed(*args, **kwargs):
                if threading.get_ident() != main:
                    return original(*args, **kwargs)
                start = now()
                cpu = time.thread_time()
                event = dict(method=label or method, start=start)
                if method == "_dispatch":
                    event["action"] = args[0]
                if method == "choose_source":
                    event["session"] = args[1].session.id
                    event["source"] = args[2]
                if method == "answer":
                    event["lane"] = args[1].index
                    event["role"] = args[1].lane
                    event["session"] = args[1].ctrl.session.id
                try:
                    result = original(*args, **kwargs)
                finally:
                    event.update(end=now(), cpu=time.thread_time()-cpu)
                    event["duration"] = event["end"]-start
                    if event["duration"] >= .001 or method in (
                            "answer","_dispatch","_select_session","_source_menu","choose_source"):
                        spans.append(event)
                if method == "answer" and yield_gestures and result:
                    # One trip through Qt between distinct verifier actions.
                    # Never enter Qt inside the host's consent callback.
                    h.app.processEvents()
                return result

            instruments.enter_context(patch.object(obj, method, timed))

        watch(soak, "answer")
        watch(soak, "choose_source")
        watch(h.app, "processEvents")
        for method in ("_select_session","_dispatch","_source_menu","refresh_all","refresh_feed","refresh_sessions"):
            watch(h.panel, method)
        watch(h.rt, "tick_controllers")
        watch(h.rt.sessions_store, "save", label="save_session")
        watch(h.kernel.active_instance("builtin.export").plugin.service, "export_page")
        origin = now()
        start = time.monotonic()
        process_start = time.process_time()
        if not cold:
            target=start
        plan.update(hold_until=target+22,poll_until=target+26)
        row = soak.run_round(h, plan, out.with_suffix(".json"), target+28)
        elapsed = now()-origin
        cpu = time.process_time()-process_start
        h.app.processEvents()
        # Omit initial fixture setup and the startup burst before the first
        # event pump, matching the long run's event-loop measurement.
        intervals=[(b-a,a,b) for a,b in zip(ticks,ticks[1:])]
        if not intervals:
            raise RuntimeError("No Qt timer samples")
        longest,begin,end = max(intervals)
        during = [e for e in spans if e["start"]<end and e["end"]>begin]
        summary = {}
        for method in sorted({e["method"] for e in spans}):
            events = [e for e in spans if e["method"]==method]
            inside = [e for e in during if e["method"]==method]
            summary[method] = dict(
                seconds=distribution([e["duration"] for e in events]),
                in_gap=len(inside),
                in_gap_wall=sum(min(end,e["end"])-max(begin,e["start"]) for e in inside),
                in_gap_thread_cpu=sum(e["cpu"] for e in inside),
            )
        light = [s for s in row["sessions"] if s["lane"]=="light"]
        reads = [c for s in light if s.get("monitor") for c in s["calls"] if c["result"].get("ok")]
        expected=15 if plan["event"]=="regrant" else 16
        applied=(any(a["action"]=="regrant" for a in row["actions"]) if plan["event"]=="regrant"
                 else row["sessions"][0]["ui"][0]["time"]-row["sessions"][0]["start"]>=4)
        verified = (not row.get("error") and row["active"]==32 and applied
                    and (not cold or sum(bool(s.get("recovery",{}).get("continued")) for s in row["sessions"])==4)
                    and len(reads)>1 and len(row["readbacks"])==4
                    and all(c["valid"] for c in row["readbacks"])
                    and sum(bool(s.get("numeric",{}).get("valid")) for s in row["sessions"])==expected
                    and not any(row["drain"][k] for k in soak.COUNTS))
        report = dict(assessment="sample_complete" if verified else "incomplete",
                      seed=seed,slot=slot,cold=cold,startup=start-target,
                      reverse=plan["reverse"],yield_gestures=yield_gestures,
                      origin=origin,origin_monotonic=start,run_seconds=elapsed,
                      process_cpu_seconds=cpu,heartbeat_seconds=distribution([i[0] for i in intervals]),
                      outer_pump_max=row["max_pump_gap"],gap_start=begin-origin,gap_end=end-origin,
                      in_gap_events=sorted(during,key=lambda e:e["start"]),methods=summary,
                      monitor_calls=len(reads),monitor_receipt_seconds=distribution([c["duration"] for c in reads]),
                      monitor_spacing_seconds=distribution([b["time"]-a["time"] for a,b in zip(reads,reads[1:])]),
                      independent_light_s=light[-1]["end"]-light[-1]["start"])
        dump(out.with_suffix(".timing.json"),dict(report,ticks=ticks,events=spans))
        print(out.name,report["assessment"],"max Qt gap",round(longest,3),
              "longest gesture",summary["answer"]["seconds"]["maximum"],flush=True)
        return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--slot",type=int,choices=(163,224),default=224)
    p.add_argument("--cold",action="store_true")
    opts=p.parse_args()
    ensure_disposable()
    if not opts.out.resolve().is_relative_to(Path(".local/outputs").resolve()):
        p.error("Choose an evidence folder beneath .local/outputs")
    opts.out.mkdir(parents=True,exist_ok=False)
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    app=QApplication.instance() or QApplication([])
    summaries={}
    original,alternate=(5340817,2786431) if opts.cold else (2786431,5340817)
    for label,kwargs in (("original",{}),("swapped",dict(reverse_order=True)),
                         ("single",dict(yield_gestures=True)),("new",dict(seed=alternate))):
        summaries[label]=replay(opts.out/label,slot=opts.slot,cold=opts.cold,**{"seed":original,**kwargs})
        app.processEvents()
        gc.collect()
        dump(opts.out/"summary.json",summaries)
    if not all(s["assessment"]=="sample_complete" for s in summaries.values()):
        raise SystemExit("Incomplete slot. Inspect raw files before interpreting timings.")


if __name__=="__main__":
    main()
