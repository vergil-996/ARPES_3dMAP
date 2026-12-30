"""Offline, receipt-driven replay of view pressure through the ordinary Agent UI."""
from __future__ import annotations

import argparse
import contextlib
import gc
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

import numpy as np

from .soak import Lane, answer, gpu_used, view_args
from .soak_host import (PROMPTS, dump, ensure_disposable, focus, fresh, isolated_host,
                        peak, reply, request_source, tool_trace)
from .views import decide, observe, setup, state


def order_swaps(views, registered):
    """Plan swaps from the visible receipt, leaving unrelated panes in place."""
    layers={page:k for k,page in registered.items()}
    current=[(layers[v["page_id"]],v["view_id"]) for v in views if v.get("page_id") in layers]
    for position,wanted in enumerate(sorted(current)):
        if current[position]==wanted:
            continue
        other=current.index(wanted,position+1)
        request=f"order-{position}"
        yield (request,"manage_view",dict(action="swap",view_id=current[position][1],
               other_view_id=current[other][1],request_id=request))
        current[position],current[other]=current[other],current[position]


class Playback:
    """Derive page and view references exclusively from model-visible receipts."""

    def __init__(self,layers,mixed):
        self.layers=layers
        self.mixed=mixed
        self.stage="ask"
        self.registered={}
        self.opened={}
        self.failed={}
        self.requests=[]
        self.next_layer=0
        self.sent={}
        self.batch=0

    def __call__(self,settings,body,timeout,on_delta=None):
        messages=body["messages"]
        events=[]
        for message in reversed(messages):
            if message.get("role")!="tool":
                break
            events.append((message["tool_call_id"],json.loads(message["content"])))
        events.reverse()
        self.requests.append(dict(at=time.monotonic(),stage=self.stage,menu=len(body["tools"]),
            returned=[dict(id=cid,ok=r.get("ok"),error=r.get("error_code")) for cid,r in events]))
        self.batch+=1
        if self.batch>60:
            return reply(text="停止重复请求。")
        for cid,r in events:
            if cid in self.sent:
                k=self.sent[cid]
                if r.get("page_id") and (r.get("page_registered") or r.get("ok")):
                    self.registered[k]=r["page_id"]
                if r.get("view_id") and r.get("ok"):
                    self.opened[k]=r["view_id"]
                if not r.get("ok"):
                    self.failed[k]=dict(reason=r.get("error_code"),page=r.get("page_id"),
                                        registered=r.get("page_registered"),opened=r.get("view_opened"))
        if self.stage=="ask":
            self.stage="workspace"
            return request_source()
        if self.stage=="workspace":
            self.stage="prepare"
            return reply(("ws","get_workspace",{}))
        if self.stage=="prepare":
            workspace=events[-1][1]
            self.home=next(p for p in workspace["pages"] if p["page_kind"]=="builtin:home")
            if self.mixed:
                self.stage="curve"
                return reply(("profile","measure",dict(page_id=self.home["page_id"],operation="profile",axis="E")))
            self.stage="create"
            if workspace.get("views"):
                return reply(("closehome","manage_view",dict(action="close",view_id=workspace["views"][0]["view_id"],
                              request_id="close-home")))
        if self.stage=="curve":
            data=events[-1][1]
            self.stage="curve-open"
            return reply(("save","commit_result",dict(result_id=data["result_id"],revision=data["revision"],
                          page_id=data["page_id"],artifact="slice_dos",criterion="沿动量轴求和",
                          request_id="profile-save")))
        if self.stage=="curve-open":
            self.stage="create"
            pid=events[-1][1].get("result_page_id")
            if pid:
                return reply(("plot","manage_view",dict(action="open",page_id=pid,activate=False,request_id="curve")))
        if self.stage=="create":
            if self.next_layer<self.layers:
                upper=min(self.layers,next(t for t in (7,13,32,64) if self.next_layer<t))
                calls=[]
                for k in range(self.next_layer,upper):
                    cid="slice"+str(k)
                    self.sent[cid]=k
                    calls.append((cid,"create_result",view_args(self.home,k,cid,True)))
                self.next_layer=upper
                return reply(*calls)
            self.stage="recover"
        if self.stage=="recover":
            self.stage="zoom"
            calls=[]
            tried_budget=False
            for k,error in self.failed.items():
                first_budget=error["reason"]=="view_limit" and not tried_budget
                if (error["reason"]=="surface_unavailable" or first_budget) and error["page"]:
                    tried_budget |= first_budget
                    cid=f"recover{k}"
                    self.sent[cid]=k
                    calls.append((cid,"manage_view",dict(action="open",page_id=error["page"],
                        activate=False,request_id=cid)))
            if calls:
                return reply(*calls)
        if self.stage=="zoom":
            self.stage="choose"
            return reply(("refresh-targets","get_workspace",{}))
        if self.stage=="choose":
            views=events[-1][1].get("views",[])
            active={v["page_id"]:v["view_id"] for v in views if v.get("page_id")}
            self.opened={k:active[pid] for k,pid in self.registered.items() if pid in active}
            self.stage="inventory"
            calls=list(order_swaps(views,self.registered))
            calls.append(("empty","manage_view",dict(action="new_blank",activate=False,request_id="empty")))
            for k,vid in sorted(self.opened.items())[:4]:
                for action in ("activate_view","zoom","unzoom"):
                    cid=f"{action}-{k}"
                    calls.append((cid,"manage_view",dict(action=action,view_id=vid,request_id=cid)))
            return reply(*calls)
        if self.stage=="inventory":
            self.stage="done"
            return reply(("verify","get_workspace",{}))
        visible={v["page_id"] for v in events[-1][1].get("views",[]) if v.get("page_id")}
        pending=[k for k,page in self.registered.items() if page not in visible]
        self.reconciled=dict(opened=len(self.registered)-len(pending),pending=pending)
        text=f"已登记 {len(self.registered)} 张，实际打开 {self.reconciled['opened']} 张。"
        if pending:
            text+=f"受资源限制或视图已关闭，能层索引 {pending} 对应的页面已留在页面树，可在释放资源后重新打开。"
        return reply(text=text)


def pump(h):
    from PyQt5.QtCore import QEvent
    h.app.processEvents()
    if h.app.platformName()=="windows":
        from PyQt5.QtWidgets import QMessageBox
        for box in tuple(h.workspace._message_boxes):
            if box.isVisible() and box.standardButtons() == QMessageBox.Ok:
                box.button(QMessageBox.Ok).click()
    h.app.sendPostedEvents(None,QEvent.DeferredDelete)
    h.rt.tick_controllers()


def native_frame(h,out,name):
    """Read the existing VTK front buffer. Never capture another desktop window."""
    view=next((v for v in h.canvas._views.values() if v.surface_kind=="3d"),None)
    if view is None or not view.surface.native_backend:
        return dict(native=False)
    from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter
    from vtkmodules.vtkIOImage import vtkPNGWriter
    from vtkmodules.util.numpy_support import vtk_to_numpy
    capture=vtkWindowToImageFilter()
    capture.SetInput(view.surface.plotter.ren_win)
    capture.SetInputBufferTypeToRGB()
    capture.SetShouldRerender(False)
    capture.ReadFrontBufferOn()
    capture.Update()
    image=capture.GetOutput()
    scalars=image.GetPointData().GetScalars()
    if scalars is None:
        return dict(native=True,missing=True)
    rgb=vtk_to_numpy(scalars)
    writer=vtkPNGWriter()
    writer.SetInputData(image)
    writer.SetFileName(str((out/f"{name}-3d.png").resolve()))
    writer.Write()
    return dict(native=True,view=view.view_id,pixels=image.GetDimensions()[:2],
                range=[int(rgb.min()),int(rgb.max())],std=float(np.std(rgb)),
                rendered=view.surface._plotter_render_count,
                error=type(view.render_error).__name__ if view.render_error else None)


def capture(h,out,name):
    pump(h)
    snapshot=state(h)
    h.grid.grab().save(str(out/(name+".png")))
    if h.app.platformName()=="windows":
        snapshot["native"]=native_frame(h,out,name)
    return snapshot


def shape_signature(h):
    pages={p.page_id:p for p in h.ws.list_pages()}
    slots=[]
    for v in h.ws.list_views():
        p=pages.get(v.page_id)
        params=(p.provenance or {}).get("params",{}) if p else {}
        slots.append([p.page_kind if p else None,params.get("low"),params.get("up"),
                      bool(v.is_zoomed),v.view_id==h.grid.active_view_id])
    return slots


def page_inventory(h):
    """Compare page identity within a host and logical identity after reloading."""
    inventory=[]
    for p in h.ws.list_pages():
        params=(p.provenance or {}).get("params",{})
        inventory.append(dict(page=p.page_id,kind=p.page_kind,low=params.get("low"),up=params.get("up"),
                              own_source=p.source_id==h.sample["source"],
                              root=p.page_id==h.sample["page"],child=p.parent_page_id==h.sample["page"]))
    return inventory


def zoom_button(h):
    from PyQt5.QtWidgets import QAbstractButton
    return next((button for button in h.grid.window().findChildren(QAbstractButton,"display_tool_focus")
                 if button.isEnabled() and button.isVisible()),None)


def verify_native_zoom(h,out):
    initial=shape_signature(h)
    original=h.grid.active_view_id
    home=next((v.view_id for v in h.ws.list_views() if v.page_id==h.sample["page"]),None)
    result=dict(home=home,original=original)
    if not home:
        return result
    h.grid.view_clicked.emit(home)
    pump(h)
    button=zoom_button(h)
    if button is not None:
        if not h.grid.is_zoomed():
            button.click()
        for _ in range(5):
            pump(h)
            time.sleep(.03)
        result.update(zoomed=h.grid.is_zoomed(),frame=native_frame(h,out,"focused"))
        button=zoom_button(h)
        if h.grid.is_zoomed() and button is not None:
            button.click()
    if original:
        h.grid.view_clicked.emit(original)
    pump(h)
    result["restored"]=initial==shape_signature(h)
    return result


def save_layout(h,out):
    """The verifier saves the full layout manually. Do not credit it to the model."""
    from bandscope.ui.file_dialogs import RememberingFileDialog
    original=shape_signature(h)
    zoom=zoom_button(h)
    if zoom is not None and not h.grid.is_zoomed():
        zoom.click()
        pump(h)
    path=out/"compare.bsview.json"
    status=dict(before=shape_signature(h),actor="manual",pages=len(h.ws.list_pages()),zoom=h.grid.is_zoomed(),
                before_pages=page_inventory(h))
    menu=h.shell.build_context_menu("page_tree.context_menu")
    action=next(a for a in menu.actions() if a.objectName()=="builtin.persistence:menu_save_source_recipe")
    status["action"]=action.text()
    with patch.object(RememberingFileDialog,"getSaveFileName",return_value=(str(path.resolve()),"")):
        action.trigger()
    menu.deleteLater()
    if path.exists():
        status.update(sha256=hashlib.sha256(path.read_bytes()).hexdigest(),bytes=path.stat().st_size)
        (out/"Sample.npz").write_bytes((h.root/"Sample.npz").read_bytes())
    if not any(v[3] for v in original) and h.grid.is_zoomed():
        button=zoom_button(h)
        if button is not None:
            button.click()
            pump(h)
    status["returned_to_original"]=shape_signature(h)==original
    return status


def restore_layout(h,out,status):
    """Open a saved recipe through the regular file UI in an empty runtime."""
    setup(h,0,sample=False)
    result=h.data_ui.open_source_file(path=str((out/"compare.bsview.json").resolve()))
    status.update(ok=result.receipt.ok,message=result.receipt.message)
    pump(h)
    if result.receipt.ok:
        home=next(p for p in h.ws.list_pages() if p.page_kind=="builtin:home")
        h.sample=dict(source=home.source_id,page=home.page_id)
        status.update(after=shape_signature(h),restored=capture(h,out,"restored"),after_pages=page_inventory(h))
        def logical(pages):
            return [(p["kind"],p["low"],p["up"],p["own_source"],p["root"],p["child"]) for p in pages]
        before=logical(status["before_pages"])
        after=logical(status["after_pages"])
        status["same_pages"]=before==after and len(set(after))==len(after)
        status["same"]=status["before"]==status["after"] and status["same_pages"]
        if h.app.platformName()=="windows" and h.grid.is_zoomed():
            button=zoom_button(h)
            if button is not None:
                button.click()
                for _ in range(5):
                    pump(h)
                    time.sleep(.03)
                status["unzoomed"]=capture(h,out,"unzoomed")


def inspect_layers(h, registered, out, record):
    """Use the grid's close/drop signals to inspect each already registered page."""
    ids=set(registered.values())
    if not ids:
        return
    initial=state(h)
    record["initial_valid"]=[p["layer"] for p in initial["pages"] if p.get("pixels",{}).get("valid")]
    def present():
        return {v.page_id:v.view_id for v in h.ws.list_views() if v.page_id in ids}
    seen=[]
    for k,pid in sorted(registered.items()):
        open_now=present()
        before=set(p.page_id for p in h.ws.list_pages())
        if pid not in open_now:
            if len(open_now)>=13:
                h.grid.view_close_requested.emit(next(iter(open_now.values())))
            h.grid.page_drop_at_requested.emit(pid,"")
            pump(h)
        page=next((p for p in state(h)["pages"] if p["page"]==pid),{})
        seen.append(dict(expected=k, actual=page.get("layer"),page=pid,view=page.get("view"),
            valid=bool(page.get("pixels",{}).get("valid") and page.get("layer")==k
                and page.get("axis_ok") and page.get("parent")==h.sample["page"]
                and page.get("source")==h.sample["source"] and page.get("low")==k and page.get("up")==k
                and before==set(p.page_id for p in h.ws.list_pages()))))
    record.update(checked=seen,all_valid=len(seen)==h.layers and len(ids)==h.layers and all(s["valid"] for s in seen))
    record["reopened"]=capture(h,out,"reopened")


def repeat(h,record,loops):
    from PyQt5 import sip
    import psutil
    proc=psutil.Process()
    samples=[]
    candidates=[p for p in record["reopened"]["pages"] if p.get("view") and p.get("pixels")]
    if not candidates:
        raise RuntimeError("No views to reopen")
    for i in range(loops):
        expected=candidates[i%len(candidates)]
        pid=expected["page"]
        views={v.page_id:v.view_id for v in h.ws.list_views()}
        start=time.perf_counter()
        old=views[pid]
        host=h.canvas._views[old].host
        h.grid.view_close_requested.emit(old)
        pump(h)
        removed=old not in h.canvas._views and old not in h.grid.view_ids() and sip.isdeleted(host)
        challenges=[]
        if record["budget"]:
            # Both orderings of pre-mount refusal and post-mount first-frame rollback.
            for fault in (("budget","frame") if i%2==0 else ("frame","budget")):
                h.pressure=fault=="budget"
                h.fail_next=fault=="frame"
                before=len(h.frames)
                marked_time=time.perf_counter()
                h.grid.page_drop_at_requested.emit(pid,"")
                pump(h)
                absent=not any(v.page_id==pid for v in h.ws.list_views())
                if fault=="frame":
                    seen=(len(h.frames)==before+1 and h.frames[-1].get("failure")=="injected_after_mount"
                          and h.frames[-1]["page"]==pid and h.frames[-1]["view"] not in h.canvas._views)
                else:
                    notice=h.workspace.last_limit_notice() or {}
                    seen=len(h.frames)==before and notice.get("page_id")==pid
                challenges.append(dict(fault=fault,matched=seen and absent and h.ws.get_page(pid) is not None,
                                       elapsed=time.perf_counter()-marked_time))
                h.pressure=h.fail_next=False
        h.grid.page_drop_at_requested.emit(pid,"")
        pump(h)
        if i%10==9:
            gc.collect()
        rebound=next((v.view_id for v in h.ws.list_views() if v.page_id==pid),None)
        actual=next((p for p in state(h)["pages"] if p["page"]==pid),{})
        matched=bool(actual.get("pixels",{}).get("valid") and actual.get("axis_ok")
                     and actual.get("layer")==expected["layer"])
        samples.append(dict(cycle=i,removed=removed,page=pid,old=old,new=rebound,checks=challenges,
                elapsed=time.perf_counter()-start,rss=proc.memory_info().rss,views=len(h.canvas._views),
                running_heavy=h.rt.jobs.stats()["running_heavy"],
                pages=len(h.ws.list_pages()),valid=matched and removed and rebound in h.canvas._views
                and rebound!=old and all(c["matched"] for c in challenges)))
        if i%10==9:
            samples[-1]["gpu_total_used_MiB"]=gpu_used()
    record["cycles"]=samples


@contextlib.contextmanager
def concurrent(h,report):
    """Keep two real measurement workers in flight across a lightweight query."""
    ops=sys.modules[type(h.rt).__module__].operations
    calculate=ops.compute_numeric_measurement
    gate,release=threading.Event(),threading.Event()
    gate.set()
    requests=[]
    def blocked(prepared,args,**kwargs):
        item=dict(start=time.perf_counter(),worker=threading.get_ident(),page=prepared.page_id)
        requests.append(item)
        try:
            result=calculate(prepared,args,**kwargs)
            item["computed"]=time.perf_counter()
            item["released"]=release.wait(150)
            return result
        finally:
            item["end"]=time.perf_counter()
    lanes=[]
    status=report["parallel"]=dict(workers=requests)
    def progress():
        pump(h)
        for lane in lanes:
            if lane.ctrl.state in ("waiting_permission","waiting_question"):
                answer(h,lane,[h.sample],h.root)
        time.sleep(.005)
    with patch.object(ops,"compute_numeric_measurement",blocked):
        try:
            for index in (0,1,2):
                ctrl=fresh(h)
                lane=Lane(ctrl,index,dict(round=700,event="views",hourly=False),gate)
                lane.inputs=0
                ctrl.transport=lane.respond
                lanes.append(lane)
                h.panel.send_message(PROMPTS[lane.question])
                if index==1:
                    until=time.perf_counter()+10
                    while len(requests)<2 and time.perf_counter()<until:
                        progress()
            until=time.perf_counter()+10
            while lanes[2].ctrl.state not in ("idle","error") and time.perf_counter()<until:
                progress()
            status.update(light_end=time.perf_counter(),light=tool_trace(lanes[2].ctrl),
                          active=h.rt.jobs.stats())
            if h.app.platformName()=="windows":
                h.panel.close()
                pump(h)
                status["native_panel_close"]=dict(visible=h.panel.isVisible(),
                                                   remaining=h.rt.jobs.stats()["running_heavy"])
                h.panel.show()
            yield
        finally:
            status.update(end_of_views=time.perf_counter(),before_release=h.rt.jobs.stats())
            release.set()
            until=time.perf_counter()+10
            while any(lane.ctrl.state not in ("idle","error") for lane in lanes) and time.perf_counter()<until:
                progress()
            status.update(peak=peak(requests),drain=h.rt.jobs.stats(),
                          calls=[tool_trace(lane.ctrl) for lane in lanes],decisions=[lane.row["ui"] for lane in lanes])


def run(out,layers,*,mixed=False,budget=False,fail_at=None,loops=0,parallel=False,recipe=False):
    out.mkdir(parents=True,exist_ok=False)
    path=out/"result.json"
    report=dict(layers=layers,mixed=mixed,budget=budget,fail_at=fail_at,loops=loops,decisions=[],states=[],
                assessment="incomplete")
    with isolated_host() as h:
        setup(h,layers)
        ctrl=fresh(h)
        model=Playback(layers,mixed)
        ctrl.transport=model
        report.update(session=ctrl.session.id,sample=h.sample,platform=h.app.platformName(),frames=h.frames,
                      requests=model.requests,gpu_mib=[gpu_used()],before=state(h))
        last=time.perf_counter()
        gaps=[]
        checkpoints=set()
        try:
            with observe(h,fail_at=fail_at):
                report["sent"]=h.panel.send_message(PROMPTS[7]).get("ok")
                until=time.perf_counter()+450
                while time.perf_counter()<until:
                    pump(h)
                    now=time.perf_counter()
                    gaps.append(now-last)
                    last=now
                    created=sum(p.page_kind=="builtin:axis_integral" for p in h.ws.list_pages())
                    if created in (7,13,32,64) and created not in checkpoints:
                        checkpoints.add(created)
                        report["states"].append(dict(count=created,snapshot=capture(h,out,f"grid-{created}")))
                        report["gpu_mib"].append(gpu_used())
                        if created==13 and budget:
                            h.pressure=True
                        if created==32 and budget:
                            ids=[p["view"] for p in state(h,pixels=False)["pages"] if p.get("view")
                                 and p["kind"]=="builtin:axis_integral"]
                            for vid in ids[:len(ids)//2]:
                                h.grid.view_close_requested.emit(vid)
                            report["half_closed"]=len(ids)//2
                        dump(path,report)
                        last=time.perf_counter()
                    if model.stage in ("zoom","choose","inventory","done"):
                        h.pressure=False
                    if ctrl.state in ("idle","error","paused","waiting_plan"):
                        break
                    if ctrl.state in ("waiting_permission","waiting_question") and not decide(h,ctrl,report):
                        report["unhandled"]=True
                        break
                    time.sleep(.005)
                else:
                    report["timeout"]=True
                    h.panel.stop_current()
                h.pressure=False
                report.update(state=ctrl.state,calls=tool_trace(ctrl),registered=model.registered,failed=model.failed,
                              summary=getattr(model,"reconciled",None),
                              observed_failure=h.failed,max_pump_gap=max(gaps,default=0),final=capture(h,out,"final"))
                maps={p["view"]:p["low"] for p in report["final"]["pages"]
                      if p["view"] and p["kind"]=="builtin:axis_integral"}
                order=[maps[v] for v in h.grid.view_ids() if v in maps]
                enlarged=[maps.get(c["args"].get("view_id")) for c in report["calls"]
                          if c["name"]=="manage_view" and c["args"].get("action")=="zoom" and c["result"].get("ok")]
                report.update(order=order,enlarged=enlarged,
                              ordered=len(order)>=4 and order==sorted(set(order)) and enlarged==order[:4])
                before=shape_signature(h)
                references=[(v.view_id,v.page_id) for v in h.ws.list_views()]
                other_id=fresh(h).session.id
                pump(h)
                focus(h,ctrl)
                pump(h)
                report["session_switch"]=dict(other=other_id,original=ctrl.session.id,
                    same=other_id!=ctrl.session.id and h.panel.controller is ctrl and before==shape_signature(h)
                         and references==[(v.view_id,v.page_id) for v in h.ws.list_views()])
                if h.app.platformName()=="windows" and mixed:
                    report["native_zoom"]=verify_native_zoom(h,out)
                dump(path,report)
                # Explicit UI actions by the verifier remain separate from model recovery.
                if recipe:
                    focus(h,ctrl)
                    report["recipe"]=save_layout(h,out)
                with concurrent(h,report) if parallel else contextlib.nullcontext():
                    inspect_layers(h,model.registered,out,report)
                    if loops:
                        repeat(h,report,loops)
                report["gpu_mib"].append(gpu_used())
                for vid in tuple(h.grid.view_ids()):
                    h.grid.view_close_requested.emit(vid)
                pump(h)
                gc.collect()
                report.update(after_close=state(h,pixels=False),drain=h.rt.jobs.stats())
        finally:
            dump(path,report)
    if report.get("recipe",{}).get("sha256"):
        with isolated_host() as second:
            restore_layout(second,out,report["recipe"])
            dump(path,report)
    jobs=report.get("parallel",{})
    native=report.get("native_zoom",{})
    passed=(report["state"]=="idle" and report.get("ordered") and report.get("all_valid") and report["session_switch"]["same"]
            and not report["after_close"]["canvases"] and (not fail_at or report["observed_failure"])
            and not any(report["drain"][k] for k in ("pending","running","running_heavy","running_bytes",
                                                       "pending_bytes","undelivered_bytes"))
            and (not loops or (len(report.get("cycles",[]))==loops and
                 all(c["valid"] and (not parallel or c["running_heavy"]==2) for c in report["cycles"])))
            and (not recipe or (report["recipe"].get("same") and report["recipe"]["returned_to_original"]))
            and (not parallel or (jobs.get("peak")==2 and jobs.get("before_release",{}).get("running_heavy")==2
                 and any(c["result"].get("ok") for c in jobs.get("light",[]))))
            and (not mixed or report["platform"]!="windows" or
                 (native.get("zoomed") and native.get("restored")
                  and native.get("frame",{}).get("std",0)>0)))
    if passed:
        report["assessment"]="replay_verified_review_images"
    dump(path,report)
    print("state",report["state"],"registered",len(model.registered),"valid",report.get("all_valid"),
          "failed mounts",len(model.failed),"close",report["after_close"]["canvases"],flush=True)
    if not passed:
        raise SystemExit("View replay incomplete. Review result.json.")


def order_matrix(out):
    """Run one host at a time for each exact blind-cube size and layout."""
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    app=QApplication.instance() or QApplication([])
    if app.platformName()!="offscreen":
        raise ValueError("Use a separate native trial for Windows capture")
    out.mkdir(parents=True,exist_ok=False)
    status={}
    for layers in (7,13,32,64):
        for mixed in (False,True):
            tag=("mixed" if mixed else "pure")+str(layers)
            try:
                run(out/tag,layers,mixed=mixed,budget=layers>=13,fail_at=7 if layers>=13 else None,
                    loops=100 if layers==64 else 2,parallel=True,recipe=True)
                status[tag]="replay_verified_review_images"
            except SystemExit as exc:
                status[tag]="incomplete"
                print(tag,exc,flush=True)
            dump(out/"matrix.json",status)
            app.processEvents()
            gc.collect()
    if "incomplete" in status.values():
        raise SystemExit("One or more ordered view trials were incomplete.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--layers",type=int,choices=[7,13,32,64],default=7)
    p.add_argument("--mixed",action="store_true")
    p.add_argument("--budget",action="store_true")
    p.add_argument("--recipe",action="store_true")
    p.add_argument("--parallel",action="store_true")
    p.add_argument("--fail-at",type=int)
    p.add_argument("--loops",type=int,default=0)
    p.add_argument("--order-matrix",action="store_true")
    ensure_disposable()
    args=vars(p.parse_args())
    if not args["out"].resolve().is_relative_to(Path(".local/outputs").resolve()):
        p.error("Choose an output beneath .local/outputs")
    if args.pop("order_matrix"):
        order_matrix(args["out"])
    else:
        run(**args)
