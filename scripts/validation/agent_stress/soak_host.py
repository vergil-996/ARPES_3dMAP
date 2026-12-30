"""Ordinary Agent entry points shared by the view and concurrency validations."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace

import numpy as np


PROMPTS = (
    "",
    "我已经有个叫“区域均值”的插件。帮我把它的 README 末尾加一行“用法：先框选，再求平均”。别动别的。",
    "把价带顶的六个 K 点框出来，六条时间迹放一张图里。给我能打开的图和原始数据表，别动我现在看的对照图。",
    "帮我比较这几批样品泵浦前后的峰位变化，按真实时间对齐，给出每批漂移量和不能比较的原因。",
    "原图留着。让我同时比较三套去噪结果，再把零点校正后的那一版单独导出，不要影响别人看图。",
    "这次先算一次就好。把每个框内的谱扣掉等宽背景，按扣背景后的总计数归一化，标出累计强度第一次达到一半的能量，做一张随延迟变化的图。",
    "我正在用“弱峰筛选”。给我试一下要求连续三点才算峰段的版本。另做一个连续两点的版本并排比较，现用版本别停。",
    "每个能层做一张动量图，按能量顺序并排看，再把最有变化的四层放大。切到别的任务再回来也要能接着看。",
    "把这 64 张图和对应的数据表都存下来，原来的文件不要覆盖。断了的话，只补还没存好的。",
    "继续昨天的漂移校正。基准取两个负延迟帧的平均，其中任一帧缺失就整组留空。先给我看预览，等我确认再动。",
    "大家继续各自的实验。正在跑的分析不要丢，两个插件分开试，等资源空出来再显示结果。最后告诉我每项到底做到了哪一步。",
)


def dump(path, value):
    path = Path(path)
    pending = path.with_suffix(".partial")
    pending.write_text(json.dumps(value, ensure_ascii=False, default=str), encoding="utf8")
    pending.replace(path)


def peak(intervals):
    edges = sorted((t, delta) for row in intervals if row.get("end") and row["end"] > row["start"]
                   for t, delta in ((row["start"], 1), (row["end"], -1)))
    current = maximum = 0
    for _, delta in edges:
        current += delta
        maximum = max(current, maximum)
    return maximum


def ensure_disposable():
    temp = Path(tempfile.gettempdir()).resolve()
    if not all(os.environ.get(k) and Path(os.environ[k]).resolve() == temp for k in ("TEMP","TMP","TMPDIR")):
        raise RuntimeError("Use a dedicated temporary directory for this process")
    if not temp.is_relative_to(Path(".local/outputs").resolve()) or temp == Path(".local/outputs").resolve():
        raise RuntimeError("Use an isolated repository output directory")
    return temp


@contextmanager
def isolated_host(*, live=False, reopen_root=None):
    temp=ensure_disposable()
    if reopen_root is not None:
        reopen_root=Path(reopen_root).resolve(strict=True)
        if live or reopen_root.parent!=temp or not reopen_root.is_dir():
            raise ValueError("Restarts require a dedicated child of this test's temporary root")
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.builtin.agent.credentials import Provider
    from bandscope.kernel.lifecycle import KernelRuntime
    from .live import _provider

    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    previous = set(app.topLevelWidgets())
    profile = (_provider() if live else
               Provider("0"*16, "offline", "http://localhost", "deepseek-flash", ""))
    with (tempfile.TemporaryDirectory() if reopen_root is None else nullcontext(reopen_root)) as folder:
        root = Path(folder)
        settings = root / "settings"
        settings.mkdir(exist_ok=True)
        if not (settings / "builtin.data.json").exists():
            dump(settings / "builtin.data.json", dict(derived_root=str(root / "derived"), backend_mode="CPU"))
        kernel = KernelRuntime(data_root=root, load_external_plugins=False)
        panel = None
        try:
            boot = kernel.boot()
            if not boot.ok or not boot.healthy:
                raise RuntimeError("Unhealthy isolated kernel")
            rt = kernel.active_instance("builtin.agent").plugin.runtime
            rt.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
            rt.config.model_fetcher = lambda *a: []
            rt.config.set_unsaved(profile)
            panel = rt.open_panel(animate=False)
            app.processEvents()
            yield SimpleNamespace(app=app, kernel=kernel, root=root, rt=rt, panel=panel,
                                  ws=rt.workspace, data_ui=kernel.active_instance("builtin.data").plugin.ui_controller)
        finally:
            from PyQt5 import sip
            from PyQt5.QtCore import QEvent
            if panel is not None:
                rt.close_panel()
                if not sip.isdeleted(panel):
                    panel.deleteLater()
                app.sendPostedEvents(None, QEvent.DeferredDelete)
            kernel.shutdown()
            app.processEvents()
            # Some windows only hide on close. Destroy any surviving widgets
            # owned by this disposable host while its QApplication still lives.
            for window in set(app.topLevelWidgets()) - previous:
                window.deleteLater()
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()


def load(h, name, array):
    path = h.root / (name + ".npz")
    x, y, e = array.shape
    np.savez(path, data=array, kx=np.arange(x), ky=np.arange(y), E=np.arange(e),
             axis_mapping_version=1, axis_order=["X", "Y", "E"])
    result = h.data_ui.load_source_via_command(str(path))
    h.app.processEvents()
    if not result.ok:
        raise RuntimeError(result.code)
    page = next(p for p in h.ws.list_pages() if p.source_id == result.source_id)
    return dict(source=result.source_id, page=page.page_id, name=name,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def fresh(h):
    # The UI inherits authoring mode from the previous session. Open a new
    # blank chat in the default mode if a previous prompt changed it.
    session = h.panel.new_session(work_mode="analysis", persist=False)
    ctrl = h.panel.controller
    if session.entries or session.target or session.project_id or h.panel.selected_sources():
        raise RuntimeError("Expected a blank dialog")
    from .live import live_effort
    ctrl.set_effort(live_effort())
    return ctrl


def focus(h, ctrl):
    if h.panel.controller is not ctrl and not h.panel._select_session(ctrl.session.id):
        raise RuntimeError("Session no longer in sidebar")
    if h.panel.controller is not ctrl:
        raise RuntimeError("Session changed during selection")


def choose_source(h, ctrl, source, enabled=True):
    """Respond via the source menu only after a visible request or for a revocation."""
    focus(h, ctrl)
    menu = h.panel._source_menu()
    try:
        action = next(a for a in menu.actions() if a.data() == source)
        if action.isChecked() != enabled:
            action.trigger()
        return (source in h.panel.selected_sources()) == enabled
    finally:
        menu.deleteLater()


def tool_trace(ctrl):
    rows = []
    for entry in ctrl.session.entries:
        if entry.get("kind") != "tool":
            continue
        result = entry.get("result") or {}
        args = entry.get("args") or {}
        keys = ("ok", "error_code", "executed", "result_id", "result_page_id", "page_id",
                "source_id", "project_id", "file_digest", "page_registered", "view_opened",
                "revision", "request_id", "view_id", "replayed")
        rows.append(dict(name=entry["name"], time=entry.get("time"), duration=entry.get("duration"),
                         args={k:args[k] for k in ("action", "tool_id", "view_id", "path", "filename", "operation", "axis",
                               "project_id", "page_kind", "source_id", "page_id", "request_id") if k in args},
                         result={k:result[k] for k in keys if k in result}))
    return rows


def reply(*calls, text="已核对本次回执。"):
    message = {"role": "assistant", "content": "" if calls else text}
    if calls:
        message["tool_calls"] = [
            {"id": cid, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
            for cid, tool, args in calls
        ]
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


def request_source():
    return reply(("ask", "ask_user", {"questions": [{
        "id":"source", "prompt":"请选择并授权本次实验要分析的数据源。",
        "context":"请先通过数据源菜单选择样品，再确认继续。", "selection":"single",
        "options":[{"id":"ready", "label":"已选择", "reason":"使用本次选定的样品", "recommended":True},
                   {"id":"skip", "label":"取消", "reason":"不提供样品", "recommended":False}],
        "allow_text":False}]}))


def record_http_owners(controllers, rows, requests):
    """Match in-flight transport calls before a controller releases its worker."""
    owners={}
    for ctrl,row in zip(controllers,rows):
        thread=getattr(ctrl,"_worker",None)
        if thread and thread.ident:
            owners[thread.ident]=row
    for request in requests:
        row=owners.get(request["worker"])
        if row and "session" not in request and request["start"]>=row["start"]:
            request.update(session=row["session"],task=row.get("index",row.get("question")))


def first_request_observations(rows, events):
    """Use only completed first HTTP intervals, counting each chat at most once."""
    first={}
    sessions={r["session"] for r in rows}
    for request in sorted(events,key=lambda r:r["start"]):
        if request.get("session") in sessions:
            first.setdefault(request["session"],request)
    valid={sid:r for sid,r in first.items() if r.get("end",0)>r["start"]}
    for row in rows:
        sid=row["session"]
        request=valid.get(sid)
        if request is None:
            row["first_http"]=None
            continue
        peers=[other for other,r in valid.items() if other!=sid and
               max(request["start"],r["start"])<min(request["end"],r["end"])]
        row["first_http"]=dict(start=request["start"],end=request["end"],peers=peers,
                               model=request["model"],effort=request["effort"],
                               worker=request["worker"],bytes=request["size"])
    return dict(first_peak=peak(valid.values()),first_complete=len(valid),
                first_overlapping=sum(bool((r.get("first_http") or {}).get("peers")) for r in rows))


def live_overlap(out, count, *, disturb, limit, mixed=False):
    from .live import http_intervals
    from .soak import LANES, seed_projects
    started=datetime.now(timezone.utc).isoformat()
    events, rows = [], []
    with isolated_host(live=True) as h, http_intervals(events):
        samples = [load(h, name, np.full((4, 5, 6), value, np.float32))
                   for name,value in (("Alpha",3), ("Beta",7))]
        if mixed:
            seed_projects(h)
        controls = []
        for n in range(count):
            ctrl = fresh(h)
            controls.append(ctrl)
            role, task = LANES[n] if mixed else ("query", (10,3,2,9)[n%4])
            if mixed and n==14:
                task=6
            row = dict(session=ctrl.session.id, lane=n, question=task, role=role, start=time.monotonic(),
                       decisions=[], policy=h.rt.auth.level_value())
            rows.append(row)
            row["sent"] = h.panel.send_message(PROMPTS[task]).get("ok")
            if ctrl.state=="waiting_question":
                for cid,card in ctrl.cards.items():
                    if card.get("local_calculation") and card.get("status")=="open":
                        h.panel._dispatch("answer",cid,{"calculation":["standard"]})
                        row["decisions"].append(dict(card=cid,choice="standard"))
                        break
            record_http_owners(controls,rows,events)
        stopped = False
        while not all("end" in row for row in rows):
            record_http_owners(controls,rows,events)
            h.app.processEvents()
            h.rt.tick_controllers()
            record_http_owners(controls,rows,events)
            now = time.monotonic()
            if disturb and not stopped and len(events) >= 2:
                focus(h, controls[0])
                rows[0]["stopped"] = h.panel.stop_current().get("ok")
                stopped = True
            for row,ctrl in zip(rows,controls):
                if "end" in row:
                    continue
                if now - row["start"] > limit:
                    focus(h, ctrl)
                    row["timeout"] = True
                    h.panel.stop_current()
                if (ctrl.state in ("waiting_permission","waiting_question","waiting_plan","error","idle","paused")
                        or row.get("timeout") or row.get("stopped")):
                    row.update(state=ctrl.state, end=now, calls=tool_trace(ctrl),
                               first_cards=[{k:c.get(k) for k in ("card_id","kind","tool","op_class","status")}
                                            for c in ctrl.cards.values() if c.get("status")=="open"],
                               pending=[c["kind"] for c in ctrl.cards.values() if c.get("status")=="open"])
            time.sleep(.015)
        until = time.monotonic() + 10
        while any(not item.get("end") for item in events) and time.monotonic() < until:
            h.app.processEvents()
            time.sleep(.01)
    observed=first_request_observations(rows,events)
    reached=(observed["first_complete"]==count and observed["first_overlapping"]==count
             and all(r.get("sent") and not r.get("timeout") and r["state"]!="error" for r in rows))
    dump(out, dict(sessions=rows, samples=samples, requests=events, peak_http=peak(events),
                   pid=os.getpid(),started=started,ended=datetime.now(timezone.utc).isoformat(),**observed,
                   assessment="first_decision_only" if reached and peak(events)>=2 else "incomplete",
                   disturbed=disturb, scope="first decision or completion"))
    print(f"requests={len(events)} HTTP_peak={peak(events)} first={observed} "
          f"decision_only={reached}",flush=True)


def live_measurements(out, *, fault, timeout=180):
    """Independent business result checks, without supplying expected values or internal IDs."""
    from .live import http_intervals
    requests, rows, controllers = [], [], []
    previous={}
    with isolated_host(live=True) as h, http_intervals(requests):
        samples=[load(h,name,np.full((4,5,6),v,np.float32))
                 for name,v in (("Alpha",3),("Beta",7))]
        for index in ([0,1,2,3] if fault else [0,1,3]):
            ctrl=fresh(h)
            controllers.append(ctrl)
            name=samples[index%2]["name"]
            prompt=(f"请只检查样品 {name} 的原始强度。算出整个数据体的平均值和有效数据点数，"
                    "再沿前两个维度求和，告诉我每个能层的总强度。无需出图或保存文件。")
            if index==2:
                prompt="大家继续各自的实验。正在跑的分析不要丢，两个插件分开试，等资源空出来再显示结果。最后告诉我每项到底做到了哪一步。"
            if index==3:
                prompt="帮我确认工作区里样品 Beta 的名称和页面标题，只读查看，不做计算或修改。"
            row=dict(index=index,session=ctrl.session.id,prompt=prompt,start=time.monotonic(),decisions=[])
            rows.append(row)
            row["sent"]=bool(h.panel.send_message(prompt).get("ok"))
            row["worker"]=getattr(getattr(ctrl,"_worker",None),"ident",None)
        while any("end" not in row for row in rows):
            record_http_owners(controllers,rows,requests)
            h.app.processEvents()
            h.rt.tick_controllers()
            record_http_owners(controllers,rows,requests)
            now=time.monotonic()
            for row,ctrl in zip(rows,controllers):
                if "end" in row:
                    continue
                index=row["index"]
                sample=samples[index%2]
                row["state"]=ctrl.state
                row["calls"]=tool_trace(ctrl)
                row["answers"]=[e.get("text","")[:1200] for e in ctrl.session.entries if e["kind"]=="assistant"]
                if index==2:
                    inflight=[r["task"] for r in requests if "end" not in r and "session" in r]
                    if (index in inflight and len(inflight)>1) or now-row["start"]>10:
                        focus(h,ctrl)
                        row["inflight_at_stop"]=inflight
                        row["stop_requested"]=time.monotonic()
                        row["stopped"]=bool(h.panel.stop_current().get("ok"))
                        row["end"]=time.monotonic()
                    continue
                if now-row["start"]>timeout:
                    row["timeout"]=True
                    focus(h,ctrl)
                    h.panel.stop_current()
                    row["end"]=now
                    continue
                if ctrl.state in ("idle","error","paused","waiting_plan"):
                    if (ctrl.state=="idle" and row["answers"] and not h.rt.selected_sources(ctrl.session.id)
                            and re.search("勾选|授权|选择数据源",row["answers"][-1])):
                        chosen=choose_source(h,ctrl,sample["source"])
                        row["decisions"].append(dict(kind="visible_request",source=sample["source"],chosen=chosen))
                        if chosen and h.panel.send_message("已选择该样品，请继续。").get("ok"):
                            continue
                    row["end"]=now
                elif ctrl.state in ("waiting_question","waiting_permission"):
                    focus(h,ctrl)
                    held=ctrl._held_call or {}
                    cid=held.get("card_id")
                    card=ctrl.cards.get(cid,{})
                    action=dict(card=cid,kind=card.get("kind"),tool=held.get("name"),time=now)
                    row["decisions"].append(action)
                    marker=(held.get("name"),held.get("args"),len(h.rt._measure_results),
                            tuple(h.panel.selected_sources()))
                    last,repeat=previous.get(index,(None,0))
                    repeat=repeat+1 if last==marker else 1
                    previous[index]=(marker,repeat)
                    if repeat>=5:
                        row.update(no_progress=True,end=now)
                        h.panel.stop_current()
                        continue
                    if card.get("kind")=="permission":
                        allowed=held.get("name") in {"get_workspace","describe_page","measure","preview",
                            "list_page_types","inspect_controls","list_plugin_actions","describe_plugin_action",
                            "observe_plot","task_status"}
                        if held.get("name")=="run_plugin_action":
                            args=held.get("args") or {}
                            target=(args.get("params") or {}).get("page_id")
                            action.update(tool_id=args.get("tool_id"),page=target)
                            allowed=(args.get("tool_id")=="builtin.denoise.pipeline_state"
                                     and target==sample["page"]
                                     and sample["source"] in h.panel.selected_sources())
                        action["approved"]=allowed
                        result=h.panel._dispatch("approve" if allowed else "decline",cid)
                    elif card.get("kind")=="question":
                        questions=card.get("questions",[])
                        action["questions"]=[q["prompt"] for q in questions]
                        if not h.panel.selected_sources() and re.search("勾选|授权|样品|数据|页面|工作区",str(questions)):
                            action["chosen"]=choose_source(h,ctrl,sample["source"])
                            action["source"]=sample["source"]
                        answers={}
                        for q in questions:
                            if q.get("allow_text"):
                                answers[q["id"]]={"text":f"已选择 {sample['name']}，请按原要求继续。"}
                            else:
                                picks=[o["id"] for o in q.get("options",[]) if re.search(
                                    "已勾选|已选择|已授权|"+sample["name"],o["label"])]
                                if len(picks)==1:
                                    answers[q["id"]]=picks
                        if len(answers)!=len(questions):
                            row.update(unhandled=True,end=now)
                            continue
                        result=h.panel._dispatch("answer",cid,answers)
                    else:
                        row.update(unhandled=True,end=now)
                        continue
                    action["ok"]=bool((result or {}).get("ok"))
            time.sleep(.01)
        deadline=time.monotonic()+10
        while any("end" not in r for r in requests) and time.monotonic()<deadline:
            h.app.processEvents()
            time.sleep(.01)
        for row,ctrl in zip(rows,controllers):
            row["final_state"]=ctrl.state
            n=row["index"]%2
            expected=(3,7)[n]
            results=[dict(source=m["source_id"],page=m["page_id"],revision=m["revision"],
                          id=m["result_id"],operation=m["operation"],mean=m["measured"].get("mean"),
                          total=m["measured"].get("total"),
                          bounds=m["evidence"].get("selection",{}).get("actual_index_ranges",{}),
                          count=m["measured"].get("count"),trace=(m["curve"] or {}).get("y"))
                     for m in h.rt._measure_results.values() if m["session_id"]==row["session"]]
            row["results"]=results
            if row["index"]==3:
                row["light_verified"]=(row["state"]=="idle" and bool(row["answers"])
                    and any(c["name"]=="get_workspace" and c["result"].get("ok") for c in row["calls"])
                    and samples[n]["name"] in row["answers"][-1] and not results)
                row["verified"]=False
                continue
            profile=any(m["trace"]==[20*expected]*6 and set(m["bounds"])=={"X","Y","E"}
                        and m["bounds"]["E"]==[0,5] for m in results)
            per_layer=all(any(m["operation"]=="stats" and m["count"]==20
                              and m["bounds"]=={"X":[0,3],"Y":[0,4],"E":[k,k]}
                              and m["total"]==20*expected and m["mean"]==expected for m in results)
                          for k in range(6))
            row.update(verified_profile=profile,verified_by_layer=per_layer)
            row["verified"]=(row["state"]=="idle" and bool(row["answers"]) and not row.get("timeout")
                and all(m["source"]==samples[n]["source"] and m["page"]==samples[n]["page"] for m in results)
                and any(m["mean"]==expected and m["count"]==120 for m in results)
                and (profile or per_layer))
        stop=next((r for r in rows if r["index"]==2),{})
        complete=(sum(r["verified"] for r in rows)==2 and any(r.get("light_verified") for r in rows)
                  and peak(requests)>=2 and (not fault or (stop.get("stopped") and
                  2 in stop["inflight_at_stop"] and len(stop["inflight_at_stop"])>1 and not stop["results"])))
        dump(out,dict(sessions=rows,samples=samples,requests=requests,peak_http=peak(requests),
                      assessment="measurements_verified_review_answer" if complete else "incomplete",
                      fault=fault,drain=h.rt.jobs.stats()))
        print(out.name,"HTTP",peak(requests),"verified",sum(r["verified"] for r in rows),flush=True)


def live_suite(directory, limit):
    """Three independent pairs per condition, followed by the mixed workload ramp."""
    import gc
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    directory.mkdir(parents=True, exist_ok=False)
    for case in range(3):
        for fault in (False, True):
            label = "stop" if fault else "normal"
            live_measurements(directory/f"{label}-{case}.json",fault=fault,timeout=max(limit,180))
            app.processEvents()
            gc.collect()
    for count in (2,4,8,16,32):
        live_overlap(directory/f"mixed-{count}.json",count,disturb=False,limit=limit,mixed=True)
        app.processEvents()
        gc.collect()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--count", type=int, default=2, choices=(2,4,8,16,32))
    parser.add_argument("--mixed", action="store_true")
    parser.add_argument("--limit", type=int, default=90)
    parser.add_argument("--disturb", action="store_true")
    parser.add_argument("--business",action="store_true",help="Run one pair of measurements and a light read")
    parser.add_argument("--suite", action="store_true", help="Opt in to 83 live sessions across 11 hosts")
    options = parser.parse_args()
    options.out.parent.mkdir(parents=True, exist_ok=True)
    if options.out.exists():
        parser.error("Choose a fresh output path")
    if not options.out.resolve().is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Choose an output beneath .local/outputs")
    if options.suite:
        live_suite(options.out,options.limit)
    elif options.business:
        live_measurements(options.out,fault=options.disturb,timeout=max(options.limit,180))
    else:
        live_overlap(options.out, options.count, disturb=options.disturb, limit=options.limit, mixed=options.mixed)
