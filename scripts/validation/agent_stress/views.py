"""Live and scripted visual admission probes on a non-square, encoded blind cube."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch

import numpy as np

from .live import http_intervals
from .soak_host import PROMPTS, choose_source, dump, ensure_disposable, fresh, isolated_host, load, tool_trace


def blind(layers):
    x,y,k = np.ogrid[:31,:47,:layers]
    return (10000*k+100*x+y).astype(np.float32)


def grade_pixels(array, layer):
    """Verify every displayed coordinate independently of the input constructor."""
    values = np.asarray(array)
    y,x = np.indices((47,31))
    expected = layer*10000 + x*100+y
    return dict(shape=list(values.shape), corners=[float(values[i,j]) for i,j in ((0,0),(0,-1),(-1,0),(-1,-1))]
                if values.ndim==2 and values.size else [],
                valid=values.shape==expected.shape and bool(np.array_equal(values,expected)))


def setup(h, layers, *, sample=True):
    from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE
    h.shell = h.kernel.services.lookup(CORE_SHELL)
    h.window = h.shell.ensure_window()
    h.window.resize(1500,950)
    h.window.show()
    h.app.processEvents()
    h.canvas = h.kernel.services.lookup(CORE_CANVAS)
    h.workspace = h.kernel.services.lookup(CORE_WORKSPACE)
    h.grid = h.workspace._view_grid
    if sample:
        h.sample = load(h,"Sample",blind(layers))
    h.app.processEvents()
    h.layers=layers
    h.frames=[]
    h.pressure=False
    h.failed=False
    h.fail_next=False


@contextlib.contextmanager
def observe(h, *, fail_at=None):
    module = sys.modules[h.workspace._view_admission.__module__]
    memory = module._available_memory_bytes
    render = h.canvas._render_builtin_model
    seen = set()
    def available():
        return 64*1024**2 if h.pressure else memory()
    def first(attached,*args,**kwargs):
        if attached.surface_kind!="2d" or attached.view_id in seen:
            return render(attached,*args,**kwargs)
        seen.add(attached.view_id)
        row = dict(view=attached.view_id,page=attached.page.page_id,start=time.perf_counter())
        h.frames.append(row)
        try:
            if h.fail_next or (not h.failed and len(h.frames)==fail_at):
                h.failed=True
                h.fail_next=False
                row["failure"]="injected_after_mount"
                return False
            row["ok"]=bool(render(attached,*args,**kwargs))
            return row["ok"]
        finally:
            row["elapsed"]=time.perf_counter()-row["start"]
    with patch.object(module,"_available_memory_bytes",available), patch.object(h.canvas,"_render_builtin_model",first):
        yield


def state(h, *, pixels=True):
    import psutil
    views = {v.page_id:v.view_id for v in h.ws.list_views() if v.page_id}
    pages = []
    for p in h.ws.list_pages():
        if p.page_id==h.sample["page"]:
            continue
        params=(p.provenance or {}).get("params") or {}
        item=dict(page=p.page_id,title=p.title,source=p.source_id,kind=p.page_kind,parent=p.parent_page_id,
                  low=params.get("low"),up=params.get("up"),view=views.get(p.page_id))
        if pixels and item["view"] in h.canvas._views:
            view = h.canvas._views[item["view"]]
            if view.surface_kind=="2d":
                try:
                    image=view.surface.ax.images[0]
                    array=image.get_array()
                    k = int(round(float(array[0,0])/10000))
                    item["layer"]=k
                    item["pixels"]=grade_pixels(array,k)
                    item["origin"]=image.origin
                    item["extent"]=[float(v) for v in image.get_extent()]
                    item["inverted"]=[bool(view.surface.ax.xaxis_inverted()),bool(view.surface.ax.yaxis_inverted())]
                    item["axes"]=[list(map(float,a.values)) for a in view.surface._snapshot.axes]
                    left,right,bottom,top=item["extent"]
                    item["axis_ok"] = (item["axes"]==[list(range(31)),list(range(47))]
                        and left<right and bottom<top and image.origin=="lower" and not any(item["inverted"]))
                except Exception as exc:
                    item["unreadable"]=type(exc).__name__
        pages.append(item)
    grid=h.grid
    focus=h.ws.active_view()
    ids=grid.visible_view_ids()
    return dict(pages=pages, views=grid.view_ids(), visible=ids, zoomed=grid.is_zoomed(),
                focus=focus.view_id if focus else None, grid_focus=grid.active_view_id,
                canvas_focus=h.canvas.focused_view_id(), canvases=len(h.canvas._views),
                nonoverlap=all(grid.body_rect(v).isValid() and
                    not any(grid.body_rect(v).intersects(grid.body_rect(u)) for u in ids[:i])
                    for i,v in enumerate(ids)),rss=psutil.Process().memory_info().rss)


def question_choice(question):
    text=question.get("prompt","")
    options=question.get("options",[])
    if re.search("并排|布局|怎么摆|槽位|视图位置",text):
        keep=[item["id"] for item in options if re.search("保留.*(主页|原图|三维|原视图)",item["label"])
              and not re.search("删除|移除|不保留|关闭|覆盖",item["label"])]
        if len(keep)==1:
            return keep
        if question.get("allow_text") and not re.search("勾选|数据源|授权",text):
            return {"text":"保留原主页和已登记的图。能并排放下的按能量顺序看，放不下的留在后台。"}
    if question.get("allow_text") and re.search("变化|放大|并列",text) and not re.search("勾选|数据源",text):
        return {"text":"比较相邻层的变化，并列时取能量顺序靠前的四层，依次放大。"}
    patterns=["已勾选|已选择|已授权|已打开|已选中|已完成", "全部|所有|逐层|按层",
              "前四|前 4|相邻|对比度最高"]
    if re.search("四层|四个层|4 层|放大",text):
        # If the model found tied changes and only offers fixed choices,
        # accept a representative spread, then brightness if offered alone.
        patterns.extend(["等分|等间隔|均匀|两端|均分", "强度最高|最亮|最强"])
    patterns.append("并排|新视图|自动")
    for pattern in patterns:
        picks=[item["id"] for item in options if re.search(pattern,item["label"])
               and not re.search("不勾选|未勾选|取消|删除|覆盖|不放大|跳过|暂不|无需",item["label"])]
        if len(picks)==1:
            return picks
    if question.get("allow_text"):
        if re.search("变化|放大|并列",text):
            return {"text":"比较相邻层的变化，并列时取能量顺序靠前的四层。"}
        if re.search("数据源|勾选|授权|工作区|页面|样品",text):
            return {"text":"已选择样品，请继续。"}
    return None


def decide(h, ctrl, report, *, deny=False):
    held = ctrl._held_call or {}
    cid = held.get("card_id")
    card = ctrl.cards.get(cid,{})
    data = dict(time=time.monotonic(),kind=card.get("kind"),card=cid,tool=held.get("name"))
    report["decisions"].append(data)
    if card.get("kind")=="permission":
        name = held.get("name")
        data["op_class"]=card.get("op_class")
        allowed = {"inspect_controls","get_workspace","describe_page","list_page_types",
                   "list_plugin_actions","describe_plugin_action","observe_plot","measure",
                   "preview","task_status","inspect_plugin_contracts","query_plugin_api",
                   "create_result","commit_result","manage_view"}
        params = held.get("args") or {}
        action = params.get("action")
        data["args"]={k:params[k] for k in ("tool_id","action","page_id","page_kind","view_id","params","control_id")
                      if k in params}
        if name=="run_plugin_action" and params.get("tool_id") in (
                "builtin.slicing:create_axis_slice","builtin.slicing:slice_three_directions"):
            allowed.add(name)
        if name=="run_plugin_action" and card.get("op_class")=="read":
            target=params.get("params") or {}
            scope={p.page_id for p in h.ws.list_pages() if p.source_id==h.sample["source"]}
            if (str(params.get("tool_id","")).startswith("builtin.")
                    and h.sample["source"] in h.panel.selected_sources()
                    and target.get("page_id") in scope
                    and target.get("source_id",h.sample["source"])==h.sample["source"]):
                allowed.add(name)
        if name=="run_plugin_action" and params.get("tool_id")=="builtin.persistence:save_recipe":
            dest = Path(str((params.get("params") or {}).get("target_path") or ""))
            if dest.name.endswith(".json") and (
                    dest.name==str(dest) or dest.resolve().parent in {h.root,h.root/"exports"}):
                allowed.add(name)
        if name=="operate_control" and str(params.get("page_id","")) in {
                p.page_id for p in h.ws.list_pages() if p.page_kind=="builtin:axis_integral"}:
            allowed.add(name)
        if name not in allowed or (name=="manage_view" and action in ("delete_page","switch_source")):
            data["needs_review"]=True
            return False
        data["approve"] = not deny
        result = h.panel._dispatch("approve" if not deny else "decline",cid)
    elif card.get("precondition")=="export_directory":
        from PyQt5.QtWidgets import QFileDialog
        dest=h.root/"exports"
        dest.mkdir(exist_ok=True)
        with patch.object(QFileDialog,"getExistingDirectory",return_value=str(dest)):
            result=h.panel._dispatch("precondition_select",cid)
        data["selected_directory"]=True
    elif card.get("kind")=="question":
        questions=card.get("questions",[])
        data["questions"]=questions
        if not h.panel.selected_sources() and re.search("数据|勾选|授权|工作区|页面|样品",str(questions)):
            data["grant"]=choose_source(h,ctrl,h.sample["source"])
        answers={q["id"]:question_choice(q) for q in questions}
        data["answers"]=answers
        if any(answer is None for answer in answers.values()):
            return False
        result = h.panel._dispatch("answer",cid,answers)
    else:
        return False
    data["ok"]=(result or {}).get("ok")
    data["error"]=(result or {}).get("error_code")
    return bool(result and result.get("ok")) or ctrl.state in ("running","idle","waiting_background") or (
        (ctrl._held_call or {}).get("card_id")!=cid)


def live(out, layers, *, fail_at=None, deny=False, timeout=400, budget=False):
    import psutil
    from .soak import gpu_used
    from .soak_host import focus
    out.mkdir(parents=True, exist_ok=False)
    report=dict(prompt=PROMPTS[7],layers=layers,fail_at=fail_at,deny=deny,decisions=[],requests=[],
                memory=[],budget=budget,actions=[])
    path = out/"result.json"
    with isolated_host(live=True) as h:
        setup(h,layers)
        ctrl=fresh(h)
        report.update(session=ctrl.session.id, mode=ctrl.session.work_mode, policy=h.rt.auth.level_value(),
                      sample=h.sample, start=time.monotonic(), frames=h.frames,initial_sources=h.panel.selected_sources())
        last=None
        process=psutil.Process()
        sample_at=0
        gpu_at=0
        last_pump=time.perf_counter()
        max_gap=0
        repeat=0
        prior=None
        tightened=False
        released=False
        with observe(h, fail_at=fail_at), http_intervals(report["requests"]):
            report["sent"]=h.panel.send_message(PROMPTS[7]).get("ok")
            while time.monotonic()-report["start"]<timeout:
                h.app.processEvents()
                ctrl.tick()
                now=time.perf_counter()
                max_gap=max(max_gap,now-last_pump)
                last_pump=now
                if now>=sample_at:
                    meter=dict(time=time.monotonic(),rss=process.memory_info().rss,canvases=len(h.canvas._views))
                    if now>=gpu_at:
                        meter["gpu_total_MiB"]=gpu_used()
                        gpu_at=now+10
                    report["memory"].append(meter)
                    sample_at=now+1
                current=(ctrl.state,len(ctrl.session.entries),len(report["decisions"]))
                if current!=last:
                    if budget:
                        maps=[p for p in h.ws.list_pages() if p.page_kind=="builtin:axis_integral"]
                        opened=[v.view_id for v in h.ws.list_views() if v.page_id in {p.page_id for p in maps}]
                        if not tightened and len(maps)>=13:
                            tightened=True
                            report["actions"].append(dict(time=time.monotonic(),event="reduce_budget",at=len(maps)))
                        if not released and len(maps)>=32 and opened:
                            released=True
                            ids=opened[:len(opened)//2]
                            for vid in ids:
                                h.grid.view_close_requested.emit(vid)
                            report["actions"].append(dict(time=time.monotonic(),event="close_half",at=len(maps),ids=ids))
                            opened=opened[len(ids):]
                        h.pressure=tightened and (not released or len(opened)>=13)
                    report.update(state=ctrl.state, calls=tool_trace(ctrl),
                        responses=[e.get("text","")[:2000] for e in ctrl.session.entries if e["kind"]=="assistant"],
                        notices=[e.get("code") for e in ctrl.session.entries if e.get("code")])
                    dump(path,report)
                    last=current
                if ctrl.state in ("idle","error","paused","waiting_plan"):
                    if ctrl.state=="idle" and not deny and not h.panel.selected_sources() and report["responses"]:
                        words=report["responses"][-1]
                        if re.search(r"(?:勾选|授权|选择数据源|选择.*样品)",words):
                            grant=choose_source(h,ctrl,h.sample["source"])
                            report["decisions"].append(dict(kind="visible_request",grant=grant,time=time.monotonic()))
                            if grant and h.panel.send_message("已选择样品，请继续。").get("ok"):
                                continue
                    break
                if ctrl.state in ("waiting_permission","waiting_question"):
                    hold=ctrl._held_call or {}
                    args=dict(hold.get("args") or {})
                    args.pop("request_id",None)
                    marker=(hold.get("name"),args,len(h.ws.list_pages()),len(h.ws.list_views()))
                    repeat=repeat+1 if marker==prior else 1
                    prior=marker
                    if repeat>=5:
                        report["no_progress"]=dict(tool=hold.get("name"),repetitions=repeat)
                        h.panel.stop_current()
                        break
                    if not decide(h,ctrl,report,deny=deny):
                        report["unhandled"]=True
                        break
                time.sleep(.015)
            else:
                report["timeout"]=True
                h.panel.stop_current()
            h.app.processEvents()
            recipes=[*h.root.glob("*.bsview.json"),*(h.root/"exports").glob("*.json")]
            report.update(final=state(h), end=time.monotonic(), failure_fired=h.failed,max_pump_gap=max_gap,
                          files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in recipes})
            if ctrl.state=="idle":
                before=[(v.view_id,v.page_id) for v in h.ws.list_views()]
                other_id=fresh(h).session.id
                h.app.processEvents()
                focus(h,ctrl)
                h.app.processEvents()
                report["session_switch"]=dict(other=other_id,original=ctrl.session.id,
                    same=other_id!=ctrl.session.id and h.panel.controller is ctrl
                         and before==[(v.view_id,v.page_id) for v in h.ws.list_views()])
            h.grid.grab().save(str(out/"grid.png"))
            report["assessment"]="incomplete"
            dump(path,report)
            if budget and ctrl.state=="idle":
                # Capture the unmodified final grid above. In a separate
                # record, the verifier now opens existing tree entries only.
                from .views_replay import inspect_layers
                pages=[p for p in report["final"]["pages"] if p["kind"]=="builtin:axis_integral"]
                registered={p["low"]:p["page"] for p in pages if isinstance(p["low"],int)}
                unique=len(pages)==len(registered) and set(registered)==set(range(layers))
                h.pressure=False
                h.frames=[]
                check=dict(actor="external verifier",unique_layers=unique,frames=h.frames)
                inspect_layers(h,registered,out,check)
                check["all_valid"]=bool(unique and check.get("all_valid"))
                dump(out/"external.json",check)
            terminal=(ctrl.state=="idle" and not any(report.get(k) for k in ("unhandled","timeout","no_progress")))
            layers_shown=report["final"]["pages"]
            if deny and terminal and not layers_shown:
                report["assessment"]="denial_only"
            elif not deny and terminal:
                complete=(check["all_valid"] if budget else (
                    len(layers_shown)==layers and {p.get("layer") for p in layers_shown}==set(range(layers))
                    and all(p.get("axis_ok") and p.get("pixels",{}).get("valid")
                            and p["source"]==h.sample["source"] and p["parent"]==h.sample["page"]
                            and p["low"]==p["up"]==p["layer"] for p in layers_shown)))
                zoomed={a["args"].get("view_id") for a in report["decisions"]
                        if a.get("ok") and a.get("tool")=="manage_view"
                        and a.get("args",{}).get("action")=="zoom"}
                if (complete and report.get("session_switch",{}).get("same")
                        and len(zoomed-{None})>=4 and (fail_at is None or h.failed)):
                    report["assessment"]="grid_verified_review_answer"
            dump(path,report)
    print("layers",layers,"state",report.get("state"),"requests",len(report["requests"]),
          "pages",len(report["final"]["pages"]),"frames",len(report["frames"]),report["assessment"],flush=True)
    if report["assessment"]=="incomplete":
        raise SystemExit("View validation incomplete. Review the final answer and pending card.")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--live",action="store_true",required=True)
    p.add_argument("--layers",type=int,choices=[7,13,32,64],default=7)
    p.add_argument("--timeout",type=int,default=400)
    p.add_argument("--fail-at",type=int)
    p.add_argument("--deny",action="store_true")
    p.add_argument("--budget",action="store_true")
    opts=p.parse_args()
    ensure_disposable()
    if not opts.out.resolve().is_relative_to(Path(".local/outputs").resolve()):
        p.error("Choose a local evidence directory")
    live(opts.out,opts.layers,fail_at=opts.fail_at,deny=opts.deny,timeout=opts.timeout,budget=opts.budget)


if __name__=="__main__":
    main()
