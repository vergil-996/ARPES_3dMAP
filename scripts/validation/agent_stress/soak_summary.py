"""Read completed time slots only, and distinguish model, queue and worker overlap."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import numpy as np

from .soak_host import dump, peak


def distribution(numbers):
    if not numbers:
        return {"count":0}
    p50,p95,p99,maximum=np.percentile(numbers,[50,95,99,100])
    return dict(count=len(numbers),median=round(float(p50),5),p95=round(float(p95),5),
                p99=round(float(p99),5),maximum=round(float(maximum),5))


def summary(root):
    meta=json.loads((root/"status.json").read_text(encoding="utf8"))
    latency,light,queued,durations,gaps,offsets=[],[],[],[],[],[]
    monitor=[]
    poll_gaps=[]
    held=[]
    monitor_span=[]
    coverage,policies,errors,numeric,events=Counter(),Counter(),Counter(),Counter(),Counter()
    overlap=Counter()
    counts=Counter()
    violation=[]
    curves=[]
    hourly=[]
    evidence=Counter()
    for n in range(meta["first"],meta.get("last",-1)+1):
        path=root/f"round-{n:03}.json"
        def issue(problem,**details):
            violation.append(dict(round=n,problem=problem,**details))
        if not path.is_file():
            issue("missing")
            continue
        row=json.loads(path.read_text(encoding="utf8"))
        if row.get("error"):
            issue("exception",trace=row["error"].splitlines()[-1])
            continue
        events[row["event"]]+=1
        policies[row["policy"]]+=1
        counts["rounds"]+=1
        counts["MCP authorizations"]+=len(row["mcp"])
        counts["MCP read successes"]+=sum(bool(item["ok"]) for item in row["mcp"])
        for stale in row.get("mcp_stale",[]):
            if stale["attempted"]:
                counts["MCP stale writes attempted"]+=1
                counts[f"MCP stale response {stale['error']}"]+=1
                if stale.get("ok") or stale.get("executed"):
                    issue("stale project accepted",connection=stale["connection"])
        counts["conversations"]+=len(row["sessions"])
        counts["queued stops"]+=sum(a["action"]=="stop_queued" for a in row["actions"])
        counts["late source changes"]+=sum(a["action"] in ("retarget","regrant") for a in row["actions"])
        counts["view closes"]+=sum(a["action"]=="close_window" for a in row["actions"])
        counts["confirmed writes"]+=sum(a["action"]=="project_before_write" for a in row["actions"])
        if row["active"]!=row["count"]:
            issue("inactive conversation",count=row["active"])
        if row["count"]==32 and Counter(s["lane"] for s in row["sessions"])!=Counter(
                analysis=12,project=6,view=4,restore=4,export=4,light=2):
            issue("peak role mix changed")
        if row.get("cold"):
            overlap["waiting_permission"]=max(overlap["waiting_permission"],row["peak_waiting_permission"])
            before=row["project_files_before"]
            after=row["project_files_after"]
            if set(before)!=set(after) or any(before[k]!=after[k] for k in before if not k.endswith("README.md")):
                issue("project collateral changes")
            for lane in row["sessions"]:
                if lane["lane"]=="restore":
                    rec=lane.get("recovery",{})
                    if not (rec.get("continued") and rec["restorable"] and rec["same_task"]
                            and rec["same_after"] and rec["retained_prompt"] and rec["empty_selection"]
                            and not rec["prior_visible"] and not rec["before_calls"] and not rec["stale_card_used"]
                            and rec["saved_sha256"]==rec["reopened_sha256"] and lane["replay_prompt"]=="继续"):
                        issue("restore identity or consent mismatch",index=lane["index"])
                    else:
                        counts["cold restorations"]+=1
                elif lane["lane"]=="view":
                    if not lane.get("canvas",{}).get("valid"):
                        issue("canvas missing or wrong source",index=lane["index"])
                    else:
                        counts["visible canvases checked"]+=1
                elif lane["lane"]=="project":
                    if any(c["name"]=="write_project_file" for c in lane["calls"]):
                        counts["project edit lanes"]+=1
                    else:
                        issue("missing project edit attempt",index=lane["index"])
            for event in row["actions"]:
                if event["action"]=="close_window":
                    if not event["was_visible"] or event["visible"]:
                        issue("window not closed")
                    if row.get("hidden_windows") and not (
                            event["native"] and event["destroyed"] and event["reopened"]
                            and not event["mapped"] and not event["foreground"]):
                        issue("hidden Windows panel lifecycle failed")
                    if event["native"]:
                        counts["native panel closes"]+=1
        if row["line_count"]!=int(row["count"]>=4):
            issue("README line count",actual=row["line_count"])
        for pid,title,addition,minimum in (("area_mean","区域均值","用法：先框选，再求平均",4),
                                          ("weak_peak","弱峰筛选","连续三点或两点",23)):
            expected=f"# {title}\n"
            if row["count"]>=minimum:
                expected+=addition+"\n"
            actual={k.replace("\\","/"):v for k,v in row["projects"].items()}
            if actual.get(pid+"/README.md")!=hashlib.sha256(expected.encode("utf8")).hexdigest():
                issue("project differs from expected file",project=pid)
        if any(row["drain"][k] for k in ("pending","running","running_heavy","pending_bytes",
                                        "running_bytes","undelivered_bytes")):
            issue("not drained")
        if row["memory"]!="2M" and row["worker_peak"]>1:
            issue("measurement memory overcommit")
        if len(row["mcp"])!=2 or len({m["connection"] for m in row["mcp"]})!=2:
            issue("connection pair missing")
        if row["count"]==32 and len(row["files"])!=4:
            issue("unexpected file count",count=len(row["files"]))
        coverage[(row["count"],row["memory"],row["worker_peak"])]+=1
        gaps.append(row["max_pump_gap"])
        offsets.append(row.get("offset",0))
        durations.append(row["duration"])
        exports=row.get("exports",[])
        names=[e["name"] for e in exports if e.get("ok")]
        if len(names)!=len(set(names)):
            issue("duplicate successful export")
        if set(names)!=set(row["files"]):
            issue("written file set mismatch")
        checks=row.get("readbacks",[])
        if "readbacks" in row and Counter(c["name"] for c in checks)!=Counter(names):
            issue("delivery not read back")
        for check in checks:
            lane=next((e for e in row["sessions"] if e["session"]==check["session"]),None)
            if not check["valid"]:
                issue("unreadable delivery or incorrect contents",name=check["name"])
            elif lane is None or not any(
                    call["name"]=="create_result" and call["result"].get("ok")
                    and call["result"].get("page_id")==check["page"]
                    and call["result"].get("source_id")==check["source"]
                    for call in lane["calls"]):
                issue("delivery provenance mismatch",name=check["name"])
            else:
                counts[Path(check["name"]).suffix[1:]+" readbacks"]+=1
        counts["successful exports"]+=len(names)
        counts["measured jobs"]+=len(row["workers"])
        measures=[j for j in row["jobs"] if j["kind"]=="agent-measure"]
        if any(j["estimate_bytes"]!=row.get("M") for j in measures):
            issue("changed measurement size")
        # Check actual heavy-job intervals, including exports with estimate 0.
        limit=row["drain"]["max_memory_bytes"]
        running=[]
        for job in sorted((j for j in row["jobs"] if j["heavy"] and j["started_at"]
                           and j["ended_at"] and j["ended_at"]>j["started_at"]),key=lambda j:j["started_at"]):
            running=[j for j in running if j["ended_at"]>job["started_at"]]
            running.append(job)
            if len(running)>1 and sum(j["estimate_bytes"] for j in running)>limit:
                issue("heavy overlap above budget",job=job["id"])
        if row["hourly"]:
            if "crossing_check" in row and not row["crossing_check"]["ok"]:
                issue("hourly file, stop or ordering evidence incomplete")
            chart=row.get("chart_complete")
            stop=row.get("stopped_at")
            project=next((a["time"] for a in row["actions"] if a.get("project")=="area_mean"),None)
            stamps={a["action"]:a.get("precise") for a in row["actions"]
                    if a.get("project","area_mean")=="area_mean"}
            intervals=("chart_complete","project_before_write","hourly_stop",
                       "release_chart_receipt","release_project_write")
            nested=all(stamps.get(k) for k in intervals) and (
                max(stamps[k] for k in intervals[:2])<stamps["hourly_stop"]
                <min(stamps[k] for k in intervals[3:]))
            stopped=any(a["action"]=="hourly_stop" and a.get("ok") for a in row["actions"])
            if (row.get("nested") or row.get("race")) and not (
                    nested and stamps["release_project_write"]<stamps.get("project_written",0)
                    and (stamps["project_before_write"]<stamps["chart_complete"])==row["reverse"]
                    and not row["sessions"][0].get("numeric")
                    and not any(j["session_id"]==row["sessions"][0]["session"] for j in row["jobs"])):
                issue("hourly ordering, stop or completed write missing")
            hourly.append(dict(round=n,chart=chart,stop=stop,project=project,nested=nested,stopped=stopped,
                               stamps_ns={k:stamps[k] for k in (*intervals,"project_written") if k in stamps},
                               separation=stop-chart if stop and chart else None))
            if not (stopped and stop and project and chart and max(chart,project)<=stop):
                issue("hourly events incomplete")
            elif (row.get("nested") or row.get("race")) and not nested:
                issue("stop outside chart and project hold")
        workers=row["worker_peak"]
        jobs_active=[dict(start=j["started_at"],end=j["ended_at"]) for j in row["jobs"] if j["started_at"]]
        export_jobs=[dict(start=j["started_at"],end=j["ended_at"]) for j in row["jobs"]
                     if j["started_at"] and j["kind"].startswith("agent-export")]
        for key,value in dict(active=row["active"],scripted_intervals=row["provider_peak"],numeric=workers,
                              numeric_compute=row.get("compute_peak",0),
                              jobs=peak(jobs_active),export_jobs=peak(export_jobs),export_service=peak(exports),
                              pending=row["peak_pending"],protocol_pairs=len(row["mcp"])).items():
            overlap[key]=max(overlap[key],value)
        for j in row["jobs"]:
            if j["started_at"]:
                queued.append(j["started_at"]-j["created_at"])
            if j["state"]=="cancelled" and not j["started_at"]:
                if j.get("delivered"):
                    issue("stopped request was delivered",job=j["id"])
        for action in row["actions"]:
            if action["action"] in ("stop_queued","regrant","retarget"):
                job=next((j for j in row["jobs"] if j["id"]==action["job"]),{})
                lane=next((s for s in row["sessions"] if s["session"]==job.get("session_id")),{})
                if not job or not lane or lane.get("numeric"):
                    issue("revoked or cancelled result retained",job=action["job"])
                elif action["action"]=="stop_queued":
                    if (action["before"]!="queued" or action["after"]!="cancelled"
                            or job["state"]!="cancelled" or job["started_at"] or job["delivered"]):
                        issue("queued stop missed",job=action["job"])
                elif not any(c["result"].get("error_code")=="revoked" for c in lane["calls"]):
                    issue("late response not rejected",job=action["job"])
        actions={a["action"] for a in row["actions"]}
        if row["event"] in {"regrant","retarget","close_window","stop_queued"}:
            if row["event"] in actions:
                evidence[row["event"]]+=1
            else:
                issue("scheduled intervention missing",event=row["event"])
        if row.get("race") and "regrant" not in actions:
            issue("source grant did not change during crossing")
        if row["event"] in ("slow","reverse"):
            first,second=(e["requests"][0] if e["requests"] else {} for e in row["sessions"][:2])
            start,end=("precise_start","precise_end") if "precise_end" in first else ("start","end")
            if row["event"]=="reverse":
                if (start in first and start in second and end in first and end in second
                        and first[start]<second[start]<second[end]<first[end]):
                    evidence["reverse"]+=1
                else:
                    issue("reverse-order delivery missed")
            if row["event"]=="slow":
                target=second if row["reverse"] else first
                if target.get("end",0)-target.get("start",0)>=row["delay"]-.02:
                    evidence["slow"]+=1
                else:
                    issue("slow provider response missed")
        if row["event"]=="confirmation":
            e=row["sessions"][0]
            if e["ui"] and e["ui"][0]["time"]-e["start"]>=3.98:
                evidence["confirmation"]+=1
            else:
                issue("consent not held")
        if row["event"]=="duplicate":
            lanes=[e for e in row["sessions"] if e["lane"]=="export"]
            if lanes and all(sum(r["name"]=="export_map" for r in e["calls"])>=2 for e in lanes):
                evidence["duplicate"]+=1
            else:
                issue("duplicate not replayed for all exports")
        if row["event"]=="disconnect":
            if any(e.get("interrupted") for e in row["sessions"][1]["requests"]):
                evidence["disconnect"]+=1
            else:
                issue("provider disconnect missing")
        if row["event"]=="memory" and row.get("M") and row["drain"]["max_memory_bytes"]=={
                "2M":2*row["M"],"2M-1":2*row["M"]-1,"M-1":row["M"]-1}[row["memory"]]:
            evidence["memory"]+=1
        if row.get("hold_until") and not any(w.get("held_from",float("inf"))<row["hold_until"]<=w["end"]
                                            for w in row["workers"]):
            issue("held worker missing")
        held.extend(w["end"]-w["held_from"] for w in row["workers"] if w.get("held_from"))
        round_latency=[]
        for e in row["sessions"]:
            if e.get("end"):
                elapsed=e["end"]-e["start"]
                if not e.get("monitor"):
                    latency.append(elapsed)
                    round_latency.append(elapsed)
                if e["lane"]=="light":
                    if e.get("monitor"):
                        reads=[r for r in e["calls"] if r["name"] in ("list_page_types","get_workspace")
                               and r["result"].get("ok")]
                        counts["monitor reads"]+=len(reads)
                        if reads:
                            counts["rounds with monitor"]+=1
                            monitor_span.append(reads[-1]["time"]-reads[0]["time"])
                            poll_gaps.extend(b["time"]-a["time"] for a,b in zip(reads,reads[1:]))
                        monitor.extend(r["duration"] for r in reads if isinstance(r.get("duration"),(int,float)))
                    else:
                        light.append(elapsed)
                    if not any(c["name"]=="list_page_types" and c["result"].get("ok") for c in e["calls"]):
                        issue("light query never served",index=e["index"])
            if e.get("timeout") or not e.get("sent"):
                issue("timeout or rejected",index=e["index"])
            counts["mock requests"]+=len(e["requests"])
            counts["UI decisions"]+=len(e["ui"])
            counts["approvals"]+=e["approvals"]
            counts["tool receipts"]+=len(e["calls"])
            result=e.get("numeric")
            if result:
                numeric[result["operation"]]+=1
                if not result["valid"]:
                    issue("wrong measurement",index=e["index"])
            for call in e["calls"]:
                if call["result"].get("error_code"):
                    errors[call["result"]["error_code"]]+=1
                if call["name"].startswith("export_"):
                    counts["export receipts"]+=1
        curves.append(dict(round=n,seconds=round(row["start"]-meta["start"],3),
                         max_rss=max((v[1] for v in row["rss"]),default=0),
                         max_private=max((v[1] for v in row.get("commit",[]) if v[1] is not None),
                                         default=None),
                         response_p95=distribution(round_latency).get("p95"),pump_gap=row["max_pump_gap"],
                         measured_peak=row["worker_peak"],memory=row["memory"],
                         gpu_total_used_MiB=row.get("gpu_total_used_MiB")))
    if meta.get("endpoint_ok") is False or ("first_to_last_start" in meta and
            meta["first_to_last_start"]<meta["rounds"]*meta["period"]):
        violation.append(dict(problem="endpoint check incomplete"))
    completed=meta.get("done") and not violation and counts["rounds"]==meta["rounds"]
    return dict(assessment="host_replay_verified" if completed else "incomplete",
                meta=meta,counts=counts,policies=policies,events=events,interventions=evidence,errors=errors,numeric=numeric,
                overlap=overlap,coverage=[dict(sessions=c,memory=m,peak=w,rounds=k)
                    for (c,m,w),k in sorted(coverage.items())],
                conversations_per_hour=counts["conversations"]*3600/max(meta.get("elapsed",0),.01),
                seconds=dict(response=distribution(latency),light=distribution(light),
                    monitor_tool=distribution(monitor),monitor_interval=distribution(poll_gaps),
                    monitor_span=distribution(monitor_span),held_worker=distribution(held),
                    queued=distribution(queued),slot=distribution(durations),
                    pump_gap=distribution(gaps),offset=distribution(offsets)),
                hourly=hourly,violations=violation,curves=curves)


def plot(report, path):
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    rows=report["curves"]
    if not rows:
        return
    minutes=[r["seconds"]/60 for r in rows]
    fig=Figure(figsize=(12,8),dpi=150,facecolor="white")
    FigureCanvasAgg(fig)
    axes=fig.subplots(3,1,sharex=True)
    fig.subplots_adjust(left=.10,right=.97,top=.86,hspace=.34,bottom=.09)
    fig.text(.10,.94,"BandScope    /    Concurrent host replay",fontsize=19,weight="bold",color="#163951")
    fig.text(.10,.90,f"{len(rows)} slots  •  Seed {report['meta']['seed']}  •  "
             f"{report['counts']['conversations']:,} conversations  •  "
             "GPU memory includes all processes on the device",fontsize=10,color="#495d69")
    axes[0].plot(minutes,[r["max_rss"]/1024**2 for r in rows],color="#116b74",label="Process RSS, sampled peak")
    if any(r.get("max_private") is not None for r in rows):
        axes[0].plot(minutes,[r["max_private"]/1024**2 if r.get("max_private") is not None else np.nan
                              for r in rows],color="#6b4f95",label="Private commit, sampled peak")
    axes[0].plot(minutes,[sum(r["gpu_total_used_MiB"]) if r["gpu_total_used_MiB"] else np.nan for r in rows],
                 color="#bc6234",label="GPU memory in use")
    axes[0].set_ylabel("Memory (MiB)")
    axes[1].plot(minutes,[r["response_p95"] for r in rows],color="#116b74",linewidth=1,
                 label="Session P95 including injected delays")
    axes[1].plot(minutes,[r["pump_gap"] for r in rows],color="#bc6234",
                 label="Longest UI pump interval including driver actions")
    axes[1].set_ylabel("Latency (s)")
    for budget,color in (("2M","#116b74"),("2M-1","#bc6234"),("M-1","#6b4f95")):
        subset=[r for r in rows if r["memory"]==budget]
        axes[2].scatter([r["seconds"]/60 for r in subset],[r["measured_peak"] for r in subset],
                        color=color,label=budget,s=8)
    axes[2].set_ylabel("In-flight workers")
    axes[2].set_xlabel("Elapsed time (min)")
    axes[2].set_ylim(-.25,2.8)
    axes[2].set_yticks((0,1,2))
    for axis in axes:
        for hour in range(60,int(max(minutes)),60):
            axis.axvline(hour,color="#778b9e",linestyle=":",linewidth=.7,zorder=0)
        axis.spines[["top","right"]].set_visible(False)
        axis.set_axisbelow(True)
        axis.grid(axis="y",color="#dbe4e7",linewidth=.7)
        axis.tick_params(colors="#52616b",labelsize=9)
        axis.legend(frameon=False,ncol=3,loc="lower left",bbox_to_anchor=(0,1),borderaxespad=0)
    fig.savefig(path)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("root",type=Path)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--plot",type=Path)
    args=p.parse_args()
    report=summary(args.root)
    dump(args.out,report)
    if args.plot:
        plot(report,args.plot)
    print(report["counts"],report["overlap"],"violations",len(report["violations"]))
    if report["assessment"]=="incomplete":
        raise SystemExit("Run incomplete. Inspect the output report before interpreting the plots.")
