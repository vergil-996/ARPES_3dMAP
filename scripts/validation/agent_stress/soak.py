"""Long-running, deterministic host exercise through ordinary disposable chats.

No credentials. The synthetic provider learns target IDs only from the host's
actual messages. It exercises a representative action per lane, not a full
solution of each scientific problem. Use soak_host --live for transport timing.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest.mock import patch

import numpy as np

from .soak_host import (PROMPTS, choose_source, dump, ensure_disposable, focus, fresh,
                        isolated_host, load, peak, reply, request_source, tool_trace)

clock = time.monotonic


def wait_until(deadline, *, read_clock=clock, sleep=time.sleep):
    """A completed sleep can precede the next Windows monotonic clock tick."""
    now=read_clock()
    while now<deadline:
        sleep(deadline-now)
        now=read_clock()


EVENTS = ("slow", "reverse", "stop_queued", "confirmation", "regrant",
          "duplicate", "disconnect", "retarget", "memory", "close_window")
LANES = (("analysis", 2), ("analysis", 3), ("light", 10), ("project", 1),
         ("analysis", 4), ("analysis", 5), ("export", 8), ("view", 7),
         ("restore", 9), ("project", 1), ("analysis", 2), ("analysis", 3),
         ("analysis", 4), ("analysis", 5), ("project", 1), ("light", 10),
         ("analysis", 2), ("analysis", 3), ("analysis", 4), ("analysis", 5),
         ("project", 1), ("project", 1), ("project", 6),
         ("export", 8), ("export", 8), ("export", 8),
         ("view", 7), ("view", 7), ("view", 7),
         ("restore", 9), ("restore", 9), ("restore", 9))
COUNTS = ("pending", "running", "running_heavy", "pending_bytes", "running_bytes", "undelivered_bytes")
LINE = "用法：先框选，再求平均"


def utc():
    return datetime.now(timezone.utc).isoformat()


def gpu_used():
    try:
        raw = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True, timeout=3, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return [int(v.strip()) for v in raw.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inspect_delivery(path, expected):
    """Read the original file while it is still in the disposable host."""
    result = {"name":path.name, "valid":False}
    try:
        if path.suffix == ".png":
            from PyQt5.QtGui import QImage
            frame = QImage(str(path))
            result.update(width=frame.width(), height=frame.height(), valid=not frame.isNull())
        elif path.suffix == ".csv":
            with path.open(encoding="utf-8-sig", newline="") as src:
                grid = list(csv.reader(src))
            row, col = (s.strip().lower() for s in grid[0][0].split("/"))
            rows = np.array([line[0] for line in grid[1:]], float)
            cols = np.array(grid[0][1:], float)
            values = np.array([line[1:] for line in grid[1:]], float)
            if row in {"ky", "y"}:
                rows, cols = cols, rows
                values = values.T
            result.update(axes=[row, col], x=rows.tolist(), y=cols.tolist(),
                          values=values.tolist(), expected=expected,
                          valid=(row, col) in {("kx","ky"), ("ky","kx"), ("x","y"), ("y","x")}
                          and np.array_equal(rows, np.arange(4))
                          and np.array_equal(cols, np.arange(5))
                          and np.array_equal(values, np.full((4,5), expected)))
    except (OSError, UnicodeError, ValueError, IndexError, csv.Error) as exc:
        result.update(error=type(exc).__name__)
    return result


def seed_projects(h):
    """Create independent, pre-existing fixtures before any user request."""
    for pid,name in (("area_mean","区域均值"), ("weak_peak","弱峰筛选")):
        project = h.rt.projects.root / pid
        project.mkdir(parents=True)
        dump(project / "plugin.json", dict(manifest_version=2, id=pid, name=name, version="1.0.0",
             api_version="2.0", requires_app=">=2.3.0,<3.0.0", entry_point="entry:Plugin",
             contributes={}, action_access={"version":1,"actions":{}}))
        (project / "entry.py").write_text(
            "from bandscope.contracts.plugin import BandScopePlugin\nclass Plugin(BandScopePlugin):\n    pass\n",
            encoding="utf8")
        (project / "README.md").write_bytes(("# " + name + "\n").encode())


def view_args(page, layer, request_id, opened):
    return dict(page_kind="builtin:axis_integral", source_id=page["source_id"],
                parent_page_id=page["page_id"], title=f"XY-{layer}",
                params=dict(plane="xy", axis_index=2, low=layer, up=layer),
                open_view=opened, activate=False, request_id=request_id)


def schedule(n, seed):
    rng = random.Random(seed + n)
    return dict(round=n, seed=seed+n, event=EVENTS[n%10], count=(2,4,8,16)[n] if n<4 else 32,
                reverse=bool(rng.getrandbits(1)), hourly=(n+1)%120 == 0,
                memory=("2M","2M-1","M-1")[n%3], delay=rng.uniform(.15,.45))


def prepare_cold_sessions(h, indices):
    """Use ordinary chats and leave each unanswered permission in its own session."""
    history={}
    for index in indices:
        ctrl=fresh(h)
        def read_workspace(*args, **kwargs):
            return reply(("initial-read","get_workspace",{}))
        ctrl.transport=read_workspace
        result=h.panel.send_message(PROMPTS[9])
        until=clock()+8
        while ctrl.state=="running" and clock()<until:
            h.app.processEvents()
            h.rt.tick_controllers()
            time.sleep(.005)
        cid=(ctrl._held_call or {}).get("card_id")
        card=ctrl.cards.get(cid,{})
        if (not result.get("ok") or ctrl.state!="waiting_permission" or card.get("tool")!="get_workspace"
                or card.get("status")!="open" or tool_trace(ctrl)):
            raise RuntimeError(f"Failed to leave a clean permission in lane {index}: {ctrl.state}")
        session=ctrl.session.id
        path=h.rt.sessions_store.root/(session+".json")
        if not path.resolve().is_relative_to(h.root.resolve()) or not path.is_file():
            raise RuntimeError("The host did not save the unfinished conversation in its test root")
        history[index]=dict(session=session,task=ctrl.task.id,prior_card=cid,
                            saved_sha256=fingerprint(path),before=ctrl.state)
    return history


@contextlib.contextmanager
def round_host(scenario):
    indices=[i for i,(lane,_) in enumerate(LANES[:scenario["count"]]) if lane=="restore"]
    if not scenario.get("cold") or not indices:
        with isolated_host() as h:
            yield h
        return
    with tempfile.TemporaryDirectory() as folder:
        with isolated_host(reopen_root=folder) as initial:
            history=prepare_cold_sessions(initial,indices)
        del initial
        gc.collect()
        with isolated_host(reopen_root=folder) as h:
            for record in history.values():
                path=h.rt.sessions_store.root/(record["session"]+".json")
                record["reopened_sha256"]=fingerprint(path)
            h.recovery=history
            h.panel.refresh_sessions()
            yield h


def open_round_chat(h,index):
    record=getattr(h,"recovery",{}).get(index)
    if record is None:
        return fresh(h),None
    if not h.panel._select_session(record["session"]):
        raise RuntimeError("Saved conversation missing from the sidebar")
    ctrl=h.panel.controller
    record.update(restorable=ctrl._restorable_pending, prior_state=ctrl.state,
                  prior_visible=ctrl.cards.get(record["prior_card"],{}).get("status")=="open",
                  empty_selection=not h.panel.selected_sources(),before_calls=len(tool_trace(ctrl)),
                  same_task=bool(ctrl.task and ctrl.task.id==record["task"]),
                  retained_prompt=any(e.get("kind")=="user" and e.get("text")==PROMPTS[9]
                                      for e in ctrl.session.entries))
    if (ctrl.session.id!=record["session"] or not record["restorable"] or not record["same_task"]
            or not record["retained_prompt"] or record["prior_visible"] or not record["empty_selection"]
            or record["before_calls"]):
        raise RuntimeError(f"Invalid restored session: {record}")
    ctrl.set_effort("high")
    return ctrl,record


class Lane:
    def __init__(self, ctrl, index, scenario, gate):
        self.ctrl, self.scenario, self.gate = ctrl, scenario, gate
        self.lane, self.question = LANES[index]
        self.index = index
        self.inputs = index % 2
        self.key = f"r{scenario['round']}-n{index}"
        self.row = dict(session=ctrl.session.id, lane=self.lane, index=index, question=self.question,
                        calls=[], ui=[], requests=[], start=clock())
        self.last_export = None
        self.step = 0
        self.last = None
        self.acted = set()
        self.entered = threading.Event()
        self.monitor = index == 2 and "poll_until" in scenario
        self.row["monitor"] = self.monitor

    def respond(self, settings, body, timeout, on_delta=None):
        event = dict(start=clock(), precise_start=time.perf_counter_ns(), worker=threading.get_ident())
        self.row["requests"].append(event)
        self.entered.set()
        try:
            msg = body["messages"][-1]
            menu = {item["function"]["name"] for item in body.get("tools", [])}
            event["menu"] = len(menu)
            if self.step == 0:
                if not self.gate.wait(15):
                    raise TimeoutError("initial burst")
                if self.scenario["event"] in ("slow", "reverse") and self.index in (0,1):
                    if self.index == (0 if self.scenario["event"]=="reverse" else int(self.scenario["reverse"])):
                        time.sleep(self.scenario["delay"])
                if self.scenario["event"] == "disconnect" and self.index == 1 and len(self.row["requests"]) == 1:
                    event["interrupted"] = True
                    raise ConnectionResetError("injected disconnect")
            self.step += 1
            if self.step > (25 if self.monitor else 9):
                return reply(text="本次测试已停止，未继续操作。")
            data = json.loads(msg["content"]) if msg.get("role") == "tool" else {}
            if msg.get("role") == "tool" and data.get("ok") is False:
                event["error"] = data.get("error_code")
                return reply(text="操作未完成，已保留此前结果。")
            response = self.plan(body, menu, data)
            if response:
                call_id, name, args = response
                event["call"] = name
                if name not in menu:
                    event["unavailable"] = name
                    return reply(text="当前对话尚不能执行此操作。")
                return reply((self.key+"-"+call_id, name, args))
            if self.lane not in ("project","light") and self.step == 1:
                event["call"] = "ask_user"
                return request_source()
            return reply()
        except Exception as exc:
            event["exception"] = type(exc).__name__
            raise
        finally:
            event["end"] = clock()
            event["precise_end"] = time.perf_counter_ns()

    def plan(self, body, menu, data):
        if self.lane == "light":
            if self.monitor and self.step>1 and clock()<self.scenario["poll_until"]:
                time.sleep(min(1.5,max(0,self.scenario["poll_until"]-clock())))
                name="get_workspace" if self.step%2==0 else "list_page_types"
                return f"poll{self.step}",name,{}
            return ("q", "list_page_types", {}) if self.step == 1 else None
        if self.lane == "project":
            if self.step == 1:
                system = "\n".join(m["content"] for m in body["messages"] if m["role"] == "system")
                match = re.search(r"工程：[^\n]*?（id：([a-z0-9_]+)）", system)
                if not match:
                    self.row["unbound"] = True
                    return None
                return "read", "read_project_file", dict(project_id=match[1], path="README.md")
            if self.step == 2 and data.get("file_digest"):
                suffix = LINE if self.question == 1 else "连续三点或两点"
                if suffix in data.get("content",""):
                    return None
                return "edit", "write_project_file", dict(project_id=data["project_id"], path="README.md",
                    content=data["content"] + suffix + "\n", baseline=data["file_digest"], request_id=self.key)
            return None
        if self.step == 2:
            return "ws", "get_workspace", {}
        if self.step == 3:
            page = next((p for p in data.get("pages",[]) if p.get("page_kind") == "builtin:home"), None)
            if not page:
                self.row["no_page"] = True
                return None
            if self.lane=="export" and self.index==23 and self.scenario["hourly"]:
                return "curve", "measure", dict(page_id=page["page_id"], operation="profile", axis="E")
            if self.lane in ("analysis", "restore"):
                args = dict(page_id=page["page_id"], source_id=page["source_id"], operation="stats")
                if self.index%4 >= 2 or self.lane == "restore":
                    args.update(operation="profile",axis="E")
                return "measure", "measure", args
            return "page", "create_result", view_args(page, self.index%6, self.key, self.lane == "view")
        png = self.scenario["hourly"] and self.index == 23
        if png and self.step == 4 and data.get("measured"):
            trace = data["measured"]["trace"]
            if trace["minimum"] != trace["maximum"]:
                raise ValueError("Cannot reconstruct a nonconstant curve from the extrema")
            curve = dict(curve_kind="builtin:generic_curve",label="E profile",xlabel="E",
                         x_axis_key="E",x_data=list(range(trace["size"])),y_data=[trace["minimum"]]*trace["size"])
            return "curvepage","create_result",dict(page_kind="builtin:generic_curve",
                source_id=data["source_id"],parent_page_id=data["page_id"],title="E profile",
                params=dict(base_curve=curve),open_view=False,activate=False,request_id=self.key)
        if self.step == 4+int(png) and self.lane == "export" and data.get("page_id"):
            fmt = "png" if png else "csv"
            self.last_export = dict(page_id=data["page_id"], fmt=fmt, kind="figure" if png else "data",
                                    filename=self.key+"."+fmt, request_id=self.key+"-save")
            return "export", "export_1d" if png else "export_map", self.last_export
        if self.step == 5 and self.scenario["event"]=="duplicate" and self.last_export:
            return "dup", "export_map", self.last_export
        return None


def grant_pair(h, lane, count=2):
    from PyQt5.QtWidgets import QMessageBox
    from bandscope.builtin.agent.mcp import Protocol
    focus(h, lane.ctrl)
    if not h.panel._enable_mcp()["ok"]:
        raise RuntimeError("MCP bridge failed")
    h.app.processEvents()
    pairs = []
    for index in range(count):
        protocol = Protocol(h.rt._approve_mcp_client, h.rt._report_mcp_tool)
        name = f"local-{index}"
        def accept(box):
            # Nested QMessageBox.exec_ crashes on the Windows offscreen Qt
            # plugin. Exercise the same question and buttons without nesting.
            yes = name in box.text() and "MCP" in box.text()
            box.button(QMessageBox.Yes if yes else QMessageBox.No).click()
            return box.result()
        with patch.object(QMessageBox, "exec_", accept):
            handshake = protocol.receive(dict(jsonrpc="2.0",id=1,method="initialize",
                params=dict(protocolVersion="2025-11-25",capabilities={},clientInfo=dict(name=name,version="1"))))
        if "result" not in handshake:
            raise RuntimeError("MCP pairing denied")
        protocol.receive(dict(jsonrpc="2.0",method="notifications/initialized"))
        pairs.append(protocol)
    return pairs


def mcp_query(protocol):
    session = protocol.session
    name = "read_project_file" if session.project_id else "get_workspace"
    args = dict(project_id=session.project_id,path="README.md") if session.project_id else {}
    response = protocol.receive(dict(jsonrpc="2.0",id=2,method="tools/call",params=dict(name=name,arguments=args)))
    data = json.loads(response["result"]["content"][0]["text"]) if "result" in response else {}
    return dict(connection=session.connection_id, session=session.session_id, active=session.active,
                project=session.project_id, tool=name, ok=data.get("ok"),
                baseline=data.get("file_digest"),
                error=data.get("error_code") or response.get("error",{}).get("code"), at=clock())


def mcp_stale_write(protocol, read, index):
    """An external client retries its own earlier file read after the chat write."""
    if not read.get("baseline"):
        return dict(attempted=False)
    args = dict(project_id=read["project"],path="README.md",baseline=read["baseline"],
                content=f"External stale edit {index}\n",request_id=f"mcp-attempt-{index}")
    response = protocol.receive(dict(jsonrpc="2.0",id=3,method="tools/call",
                                params=dict(name="write_project_file",arguments=args)))
    data = json.loads(response["result"]["content"][0]["text"]) if "result" in response else {}
    return dict(attempted=True,connection=read["connection"],project=read["project"],baseline=read["baseline"],
                ok=data.get("ok"),error=data.get("error_code") or response.get("error",{}).get("code"),
                executed=data.get("executed"),at=clock())


def answer(h, lane, samples, output, *, only_card=None):
    ctrl = lane.ctrl
    for cid,card in tuple(ctrl.cards.items()):
        if (only_card is not None and cid!=only_card) or cid in lane.acted or card.get("status")!="open":
            continue
        kind = card.get("kind")
        tool = card.get("tool")
        if kind not in ("question","permission","choice"):
            continue
        if lane.scenario["event"]=="confirmation" and lane.index == 0 and not lane.acted:
            if clock() - lane.row["start"] < 4:
                return False
        focus(h, ctrl)
        entry = dict(time=clock(), card=cid, kind=kind, tool=tool)
        lane.row["ui"].append(entry)
        lane.acted.add(cid)
        if kind == "question" and card.get("local_calculation"):
            entry["choice"]="standard"
            result=h.panel._dispatch("answer",cid,{"calculation":["standard"]})
        elif kind == "question" and card["questions"][0].get("id")=="source":
            sid = samples[lane.inputs]["source"]
            if not choose_source(h,ctrl,sid):
                raise RuntimeError("UI grant failed")
            entry["grant"] = sid
            result = h.panel._dispatch("answer",cid,{"source":["ready"]})
        elif kind == "permission":
            allowed = tool in {"measure","create_result","get_workspace","list_page_types",
                               "read_project_file","write_project_file","export_map","export_1d"}
            entry["approve"] = allowed
            if tool in ("export_map","export_1d"):
                entry.update(directory_generation=h.rt.export_generation,previous_directory=h.rt.export_dir is not None)
            result = h.panel._dispatch("approve" if allowed else "decline",cid)
        elif kind == "choice" and card.get("family")=="precondition":
            from PyQt5.QtWidgets import QFileDialog
            entry.update(directory_generation=h.rt.export_generation,
                         previous_directory=h.rt.export_dir is not None,
                         shown_generation=(ctrl._precondition_hold or {}).get("directory_generation"))
            with patch.object(QFileDialog,"getExistingDirectory",return_value=str(output)):
                result = h.panel._dispatch("precondition_select",cid)
        elif kind == "choice" and card.get("family")=="conflict":
            entry["choice"] = "skip" if any(o["id"]=="skip" for o in card["options"]) else "decline"
            result = h.panel._dispatch("choice_action",cid,entry["choice"])
        else:
            result = h.panel._dispatch("cancel_card",cid)
        entry["ok"] = (result or {}).get("ok")
        entry["code"] = (result or {}).get("error_code")
        return True
    return False


def validate_lane(h, lane, samples):
    row,ctrl = lane.row,lane.ctrl
    row.update(state=ctrl.state,task=getattr(ctrl.task,"id",None),project=ctrl.session.project_id,
               calls=tool_trace(ctrl), approvals=sum(e["kind"]=="approval" for e in ctrl.session.entries))
    if "recovery" in row:
        prior=row["recovery"]
        prior.update(continued=any(e.get("code")=="restore_continue" for e in ctrl.session.entries),
                     same_after=prior["task"]==row["task"] and prior["session"]==row["session"],
                     stale_card_used=any(c["card"]==prior["prior_card"] for c in row["ui"]))
    if lane.lane=="view" and lane.scenario.get("cold"):
        from bandscope.contracts.services import CORE_CANVAS
        canvas=h.kernel.services.lookup(CORE_CANVAS)
        receipt=next((c["result"] for c in row["calls"] if c["name"]=="create_result"),{})
        view_id=receipt.get("view_id")
        attached=canvas._views.get(view_id)
        pixels=None
        if attached is not None and attached.surface_kind=="2d" and attached.surface.ax.images:
            pixels=np.asarray(attached.surface.ax.images[0].get_array())
        page=next((p for p in h.ws.list_pages() if p.page_id==receipt.get("page_id")),None)
        row["canvas"]=dict(view=view_id,page=receipt.get("page_id"),shape=list(pixels.shape) if pixels is not None else None,
            valid=bool(receipt.get("view_opened") and pixels is not None and page and
                       attached.page.page_id==page.page_id and page.source_id==samples[lane.inputs]["source"]
                       and page.parent_page_id==samples[lane.inputs]["page"]
                       and np.array_equal(pixels,np.full((5,4),(3,7)[lane.inputs]))))
    for r in h.rt._measure_results.values():
        if r["session_id"]!=ctrl.session.id:
            continue
        sample = samples[lane.inputs]
        value = (3,7)[lane.inputs]
        metric = r["measured"]
        trace = (r.get("curve") or {}).get("y")
        passed = (metric.get("mean")==value and metric.get("count")==120 if r["operation"]=="stats"
                  else trace == [20*value]*6)
        row["numeric"] = dict(source=r["source_id"],page=r["page_id"],revision=r["revision"],
            operation=r["operation"],mean=metric.get("mean"),trace=trace,
            valid=passed and r["source_id"]==sample["source"] and r["page_id"]==sample["page"])


def run_round(h, scenario, out, deadline):
    import psutil
    if scenario.get("cold"):
        from bandscope.contracts.services import CORE_SHELL
        shell=h.kernel.services.lookup(CORE_SHELL)
        window=shell.ensure_window()
        window.resize(1350,900)
        window.show()
        h.app.processEvents()
    seed_projects(h)
    samples = [load(h,name,np.full((4,5,6),value,np.float32))
               for name,value in (("Alpha",3),("Beta",7))]
    output = h.root / "exports"
    output.mkdir()
    gate = threading.Event()
    compete = scenario.get("race",False)
    crossing = compete or scenario.get("nested",False)
    hold_workers = compete or scenario["event"] in ("stop_queued","regrant","retarget")
    release_readers = threading.Event()
    last_reader = max(1,min(10,sum(role in ("analysis","restore") for role,_ in LANES[:scenario["count"]])-2))
    sequence = threading.Lock()
    ops = sys.modules[type(h.rt).__module__].operations
    jobs = h.rt.jobs
    submit = jobs.submit
    compute = ops.compute_numeric_measurement
    lanes, workers = [], []
    rnd = dict(**scenario, samples=samples, start=clock(), workers=workers, sessions=[], mcp=[],
               jobs=[], actions=[], files={}, peak_heavy=0, peak_pending=0, rss=[], started=utc())
    if scenario.get("cold"):
        rnd["project_files_before"]={p.relative_to(h.rt.projects.root).as_posix():fingerprint(p)
            for p in h.rt.projects.root.glob("*/*") if p.name in ("entry.py","plugin.json","README.md")}
    proc = psutil.Process()
    def observed_submit(fn,**kw):
        if kw.get("kind")=="agent-measure" and "M" not in rnd:
            m = rnd["M"] = kw["estimate_bytes"]
            jobs.max_memory_bytes = {"2M":2*m, "2M-1":2*m-1,"M-1":m-1}[scenario["memory"]]
        return submit(fn,**kw)
    def measured(prepared, args, **kwargs):
        item = dict(start=clock(),worker=threading.get_ident(),page=prepared.page_id,op=args["operation"])
        with sequence:
            workers.append(item)
            ordinal=len(workers)
        try:
            item["compute_start"]=time.perf_counter_ns()
            result = compute(prepared,args,**kwargs)
            item["compute_end"]=time.perf_counter_ns()
            if hold_workers and ordinal <= 2:
                release_readers.wait(6)
            else:
                time.sleep(.55 if ordinal < 3 else .04)
            if "hold_until" in scenario and ordinal==last_reader:
                item["held_from"]=clock()
                wait_until(scenario["hold_until"])
            return result
        finally:
            item["end"] = clock()
    def report(action, **details):
        rnd["actions"].append(dict(time=clock(), precise=time.perf_counter_ns(), action=action, **details))
    def waiting(tool):
        for lane in lanes:
            if lane.ctrl.state!="waiting_permission":
                continue
            if tool=="write_project_file" and lane.question!=1:
                continue
            if tool=="export_1d" and lane.index!=23:
                continue
            if any(c.get("kind")=="permission" and c.get("tool")==tool and c.get("status")=="open"
                   and cid not in lane.acted for cid,c in lane.ctrl.cards.items()):
                return lane
        return None
    def stop_other():
        if "stopped_at" in rnd:
            return
        focus(h,lanes[0].ctrl)
        stopped = h.panel.stop_current()
        rnd["stopped_at"] = clock()
        report("hourly_stop",ok=stopped.get("ok"),session=lanes[0].ctrl.session.id)
    def respond_in_window(tool):
        # Re-enter only the test window's ordinary consent callback. The
        # driver must never dispatch a plugin, perform a write or run Qt on
        # a worker thread to manufacture an overlap.
        if threading.current_thread() is not threading.main_thread():
            report("not_ui_thread",tool=tool)
            return
        lane=waiting(tool)
        if lane:
            # A peer may have selected the same directory since the initial
            # approval was shown. Answer only that new directory question.
            initial=lane.ctrl._held_call or {}
            for step in range(2):
                current=lane.ctrl._held_call or {}
                cid=current.get("card_id")
                card=lane.ctrl.cards.get(cid,{})
                if (not cid or cid in lane.acted or current.get("name")!=tool
                        or current.get("call_id")!=initial.get("call_id")
                        or current.get("args")!=initial.get("args")
                        or not ((step==0 and card.get("kind")=="permission") or
                                (step==1 and tool=="export_1d" and card.get("kind")=="choice"
                                 and card.get("family")=="precondition"))):
                    break
                if not answer(h,lane,samples,output,only_card=cid):
                    break
                report("nested_decision",tool=tool,card=cid,kind=card["kind"],
                       code=lane.row["ui"][-1]["code"])
                if "stopped_at" in rnd:
                    break
    try:
        from bandscope.kernel import projects
        atomic_write = projects._atomic_write
        export_service = h.kernel.active_instance("builtin.export").plugin.service
        export = export_service.export_page
        def export_timed(*args,**kwargs):
            file = Path(args[2])
            timing = dict(name=file.name,start=clock(), worker=threading.get_ident())
            rnd.setdefault("exports",[]).append(timing)
            try:
                rec = export(*args,**kwargs)
                timing.update(ok=rec.ok, exists=file.is_file())
                if rec.ok and file.suffix==".png":
                    report("chart_complete",file=file.name)
                    rnd["chart_complete"] = clock()
                    if crossing:
                        if rnd.get("project_held"):
                            stop_other()
                        else:
                            respond_in_window("write_project_file")
                        report("release_chart_receipt")
                return rec
            finally:
                timing["end"]=clock()
        def write_timed(path,raw):
            if Path(path).name=="README.md" and Path(path).parent.parent==h.rt.projects.root:
                report("project_before_write",project=Path(path).parent.name)
                if scenario["hourly"] and Path(path).parent.name=="area_mean":
                    rnd["project_held"]=True
                    try:
                        if crossing and "chart_complete" not in rnd:
                            respond_in_window("export_1d")
                        if "chart_complete" in rnd:
                            stop_other()
                        report("release_project_write")
                        written=atomic_write(path,raw)
                        report("project_written",project=Path(path).parent.name)
                        return written
                    finally:
                        rnd["project_held"]=False
            return atomic_write(path,raw)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(jobs,"submit",observed_submit))
            stack.enter_context(patch.object(ops,"compute_numeric_measurement",measured))
            stack.enter_context(patch.object(export_service,"export_page",export_timed))
            stack.enter_context(patch.object(projects,"_atomic_write",write_timed))
            if scenario["round"]%20>=10 and not scenario["hourly"] and scenario["event"]!="confirmation":
                h.panel.mode.setCurrentIndex(h.panel.mode.findData("auto"))
            rnd["policy"]=h.rt.auth.level_value()
            for index in range(scenario["count"]):
                ctrl,prior = open_round_chat(h,index)
                lane = Lane(ctrl,index,scenario,gate)
                lanes.append(lane)
                rnd["sessions"].append(lane.row)
                ctrl.transport = lane.respond
                prompt = PROMPTS[lane.question]
                if prior is not None:
                    lane.row["recovery"]=prior
                    prompt="继续"
                    lane.row["replay_prompt"]=prompt
                if lane.question==6:
                    prompt = "修改插件“弱峰筛选”。把连续三点或两点的规则写到说明中。"
                    lane.row["replay_prompt"] = prompt
                lane.row["sent"] = h.panel.send_message(prompt).get("ok")
                lane.row["mode"] = ctrl.session.work_mode
                if index==0 and scenario["event"]=="reverse":
                    lane.row["ordered_entry"]=lane.entered.wait(1)
            for lane in lanes:
                if any(card.get("local_calculation") for card in lane.ctrl.cards.values()):
                    answer(h,lane,samples,output)
            rnd["active"] = sum(c.ctrl.state not in ("idle","error") for c in lanes)
            pairs = grant_pair(h, lanes[min(3,len(lanes)-1)])
            rnd["mcp"] = [mcp_query(p) for p in pairs]
            gate.set()
            ready = list(lanes)
            if scenario["reverse"]:
                ready.reverse()
            event = scenario["event"]
            last_pump = clock()
            last_sample = 0
            max_gap = 0
            disturbed = False
            source_changed = False
            while any(not lane.row.get("end") for lane in lanes):
                h.app.processEvents()
                h.rt.tick_controllers()
                now = clock()
                max_gap = max(max_gap,now-last_pump)
                last_pump = now
                if now - last_sample > .5:
                    memory=proc.memory_info()
                    rnd["rss"].append([now,memory.rss])
                    if scenario.get("cold"):
                        rnd.setdefault("commit",[]).append([now,getattr(memory,"private",None),
                                                            getattr(memory,"peak_pagefile",None)])
                    last_sample = now
                stats = jobs.stats()
                rnd["peak_heavy"] = max(rnd["peak_heavy"],stats["running_heavy"])
                rnd["peak_pending"] = max(rnd["peak_pending"],stats["pending"])
                if scenario.get("cold"):
                    waiting_count=sum(l.ctrl.state=="waiting_permission" for l in lanes)
                    rnd["peak_waiting_permission"]=max(rnd.get("peak_waiting_permission",0),waiting_count)
                # Challenge both connection-local baselines before unrelated
                # directory grants intentionally invalidate the MCP sessions.
                if "mcp_stale" not in rnd and any(a.get("project")=="area_mean" for a in rnd["actions"]):
                    rnd["mcp_stale"] = [mcp_stale_write(pair,read,index)
                                        for index,(pair,read) in enumerate(zip(pairs,rnd["mcp"]))]
                for lane in ready:
                    ctrl = lane.ctrl
                    if lane.row.get("end"):
                        continue
                    if ctrl.state in ("idle","error","paused"):
                        lane.row.update(end=clock(),terminal=ctrl.state)
                        continue
                    if now > deadline:
                        focus(h,ctrl)
                        lane.row["timeout"] = True
                        h.panel.stop_current()
                        lane.row["end"] = clock()
                        continue
                    reader=lane.lane=="analysis" or (hold_workers and lane.lane=="restore")
                    if (not disturbed or (compete and not source_changed)) and reader:
                        for job in jobs.list(session_id=ctrl.session.id,active_only=True):
                            if not disturbed and event=="stop_queued" and job.state=="queued":
                                focus(h,ctrl)
                                status = job.state
                                h.panel.stop_current()
                                report("stop_queued",job=job.id,before=status,after=job.state)
                                disturbed=True
                            if not source_changed and (compete or event in ("regrant","retarget")) and job.state=="running":
                                sid = samples[lane.inputs]["source"]
                                choose_source(h,ctrl,sid,False)
                                new = samples[1-lane.inputs if event=="retarget" else lane.inputs]["source"]
                                choose_source(h,ctrl,new)
                                report("regrant" if compete else event,job=job.id,before=sid,after=new)
                                source_changed=True
                                if not compete:
                                    disturbed=True
                            if disturbed and (not compete or source_changed):
                                release_readers.set()
                    if scenario["hourly"] and now<deadline-2:
                        if lane.index==0 and "stopped_at" not in rnd:
                            continue
                        if crossing and "chart_complete" not in rnd:
                            if lane.index==23 and waiting("export_1d"):
                                if scenario["reverse"] or not waiting("write_project_file") or not h.rt.export_dir:
                                    continue
                            if (lane.question==1 and scenario["reverse"] and waiting("export_1d")
                                    and h.rt.export_dir and waiting("write_project_file") is lane):
                                answer(h,lane,samples,output)
                                continue
                        if lane.lane=="project" and "chart_complete" not in rnd:
                            if any(c.get("tool")=="write_project_file" and c.get("status")=="open"
                                   for c in ctrl.cards.values()):
                                continue
                    if (scenario.get("late_export") and lane.lane=="export"
                            and not h.rt.export_dir and now<deadline-2):
                        delayed=lanes[6].ctrl
                        pending=(delayed.state=="waiting_permission" and
                                 (delayed._held_call or {}).get("name")=="export_map")
                        if lane.index==6 and pending:
                            if "delayed_card" not in rnd:
                                rnd["delayed_card"]=delayed._held_call["card_id"]
                                report("delayed_permission",card=rnd["delayed_card"])
                            continue
                        if ctrl._precondition_hold and not pending:
                            continue
                    if ctrl.state in ("waiting_permission","waiting_question","waiting_plan"):
                        answer(h,lane,samples,output)
                if event=="close_window" and not disturbed and workers:
                    if hasattr(h.app,"soak_probe"):
                        from .soak_windows import close_and_reopen_panel
                        report("close_window",**close_and_reopen_panel(h))
                    else:
                        before=h.panel.isVisible()
                        h.panel.close()
                        report("close_window",was_visible=before,visible=h.panel.isVisible(),
                               native=False,platform=h.app.platformName())
                        h.panel.show()
                    disturbed = True
                time.sleep(.02 if now-rnd["start"]>4 else .005)
            rnd["max_pump_gap"] = max_gap
            until = clock()+3
            while any(jobs.stats()[k] for k in COUNTS) and clock()<until:
                h.app.processEvents()
                h.rt.tick_controllers()
                time.sleep(.01)
            rnd["jobs"] = [job.snapshot() for job in jobs.list()]
            rnd["drain"] = jobs.stats()
            rnd["worker_peak"] = peak(workers)
            rnd["compute_peak"] = peak([dict(start=w["compute_start"],end=w["compute_end"])
                                       for w in workers if "compute_end" in w])
            rnd["provider_peak"] = peak([e for lane in lanes for e in lane.row["requests"]])
            for lane in lanes:
                validate_lane(h,lane,samples)
            rnd["files"] = {p.name:fingerprint(p) for p in output.iterdir() if p.is_file()}
            rnd["readbacks"] = []
            for lane in lanes:
                if not lane.last_export:
                    continue
                path = output / lane.last_export["filename"]
                if path.name in rnd["files"]:
                    check = inspect_delivery(path, (3,7)[lane.inputs])
                    check.update(session=lane.ctrl.session.id, page=lane.last_export["page_id"],
                                 source=samples[lane.inputs]["source"])
                    rnd["readbacks"].append(check)
            if "mcp_stale" not in rnd:
                rnd["mcp_stale"] = [mcp_stale_write(pair,read,index)
                                    for index,(pair,read) in enumerate(zip(pairs,rnd["mcp"]))]
            rnd["projects"] = {str(f.relative_to(h.rt.projects.root)):fingerprint(f)
                               for f in h.rt.projects.root.glob("*/README.md")}
            if scenario.get("cold"):
                rnd["project_files_after"]={p.relative_to(h.rt.projects.root).as_posix():fingerprint(p)
                    for p in h.rt.projects.root.glob("*/*") if p.name in ("entry.py","plugin.json","README.md")}
            rnd["line_count"] = (h.rt.projects.root / "area_mean/README.md").read_text(encoding="utf8").count(LINE)
            rnd["mcp_after"] = [mcp_query(p) for p in pairs]
            h.panel._disable_mcp()
            rnd["ended"] = utc()
            rnd["duration"] = clock()-rnd["start"]
    except Exception:
        rnd["error"] = traceback.format_exc()
    finally:
        gate.set()
        release_readers.set()
        dump(out,rnd)
    return rnd


def qualify(out,seed, *, cold=False):
    """Replay both late approvals on the failing seed and two independent order controls."""
    status=dict(pid=os.getpid(),started=utc(),checks=[])
    dump(out/"qualification.json",status)
    for label,base in (("original",826143),("swapped",826143),("new",seed)):
        for n in (45,77):
            scenario=schedule(n,base)
            scenario.update(late_export=True,cold=cold)
            if label=="swapped":
                scenario["reverse"]=not scenario["reverse"]
            name=f"check-{n}-{label}"
            with round_host(scenario) as h:
                row=run_round(h,scenario,out/(name+".json"),clock()+28)
            del h
            gc.collect()
            decisions=row["sessions"][6]["ui"]
            confirmed=any(d.get("kind")=="choice" and d.get("tool")=="export_map"
                and d.get("shown_generation")==0 and d.get("directory_generation")==1 and d["ok"]
                for d in decisions)
            ok=(not row.get("error") and confirmed and len(row["files"])==4 and row["line_count"]==1
                and len([e for e in row["exports"] if e["ok"]])==4 and not any(row["drain"][k] for k in COUNTS))
            status["checks"].append(dict(case=name,ok=ok,confirmed=confirmed))
            dump(out/"qualification.json",status)
            print(name,ok,"fresh confirmation",confirmed,"files",len(row["files"]),flush=True)
    status.update(ended=utc(),ok=all(c["ok"] for c in status["checks"]))
    dump(out/"qualification.json",status)
    return status["ok"]


def crossing_check(row):
    events={a["action"]:a for a in row.get("actions",[])
            if a.get("project","area_mean")=="area_mean"}
    points={action:a.get("precise") for action,a in events.items()}
    keys=("chart_complete","project_before_write","hourly_stop","release_chart_receipt",
          "release_project_write","project_written")
    nested=all(points.get(k) for k in keys) and (
        max(points[k] for k in keys[:2])<points["hourly_stop"]<min(points[k] for k in keys[3:5])
        and points["release_project_write"]<points["project_written"])
    order_ok=nested and (points["project_before_write"]<points["chart_complete"])==row["reverse"]
    stopped=events.get("hourly_stop",{})
    sessions=row.get("sessions",[])
    clean=bool(stopped.get("ok") and sessions and sessions[0]["session"]==stopped["session"]
               and not sessions[0].get("numeric") and not sessions[0].get("timeout")
               and not any(j["session_id"]==stopped["session"] for j in row["jobs"]))
    reads=row.get("readbacks",[])
    files=(len(reads)==len(row["files"])==4 and all(c["valid"] for c in reads)
           and sum(c["name"].endswith(".png") for c in reads)==1
           and len(row.get("exports",[]))==4 and all(e.get("ok") and e.get("exists") for e in row["exports"]))
    reconfirmed=any(d.get("kind")=="choice" and d.get("tool")=="export_1d"
                    and d.get("shown_generation")==0 and d.get("directory_generation")==1 and d["ok"]
                    for s in sessions for d in s["ui"])
    ok=bool(not row.get("error") and order_ok and clean and files and row.get("line_count")==1
            and row["active"]==32 and not any(row["drain"][k] for k in COUNTS)
            and not any(s.get("timeout") for s in sessions))
    return dict(ok=ok,nested=nested,order_ok=order_ok,clean_stop=clean,files=files,second_card=reconfirmed,
                points={k:points.get(k) for k in keys})


def qualify_crossings(out,seed, *, cold=False):
    """Check the four hourly schedules with the same 22s hold and 26s monitor."""
    status=dict(pid=os.getpid(),started=utc(),checks=[])
    path=out/"crossings.json"
    dump(path,status)
    for label,base in (("original",1306527),("swapped",1306527),("new",seed)):
        for n in (119,239,359,479):
            scenario=schedule(n,base)
            if label=="swapped":
                scenario["reverse"]=not scenario["reverse"]
            name=f"hourly-{n}-{label}"
            start=clock()
            scenario.update(nested=True,cold=cold,hold_until=start+22,poll_until=start+26)
            with round_host(scenario) as h:
                row=run_round(h,scenario,out/(name+".json"),start+28)
            del h
            gc.collect()
            check=crossing_check(row)
            status["checks"].append(dict(case=name,**check))
            dump(path,status)
            print(name,check,flush=True)
    status.update(ended=utc(),ok=all(c["ok"] for c in status["checks"]))
    dump(path,status)
    return status["ok"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",required=True,type=Path)
    p.add_argument("--rounds",type=int,default=480)
    p.add_argument("--first",type=int,default=0)
    p.add_argument("--seed",type=int,default=826143)
    p.add_argument("--period",type=float,default=30)
    p.add_argument("--resume",action="store_true",help="Resume interrupted process at its original deadlines")
    p.add_argument("--race",action="store_true",help="Combine the hourly crossing, queued stop and source regrant")
    p.add_argument("--late-export",action="store_true",help="Hold lane 6's approval until a peer chooses a folder")
    p.add_argument("--reverse-order",action="store_true",help="Reverse the seeded order of UI decisions")
    p.add_argument("--qualify",action="store_true",help="Check concurrent grants before starting a fresh campaign")
    p.add_argument("--qualify-hourly",action="store_true",help="Check the 12 hourly crossings, then exit")
    p.add_argument("--endpoint",action="store_true",help="Record a final host exercise beyond the full interval")
    p.add_argument("--continuous",action="store_true",help="Keep a read undelivered and poll the UI between events")
    p.add_argument("--cold",action="store_true",help="Reopen unfinished chats from disk in a fresh kernel")
    p.add_argument("--hidden-windows",action="store_true",help="Require Windows HWND creation and hidden disposal")
    opts=p.parse_args()
    if opts.qualify and opts.endpoint:
        opts.continuous=True
    ensure_disposable()
    opts.out.mkdir(parents=True,exist_ok=opts.resume)
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    if opts.hidden_windows:
        if not opts.cold or app.platformName()!="windows":
            p.error("--hidden-windows requires --cold and the Windows QPA platform")
        from .soak_windows import hidden_windows
        with hidden_windows(app,opts.out):
            run_campaign(opts,p,app)
    else:
        run_campaign(opts,p,app)


def run_campaign(opts,p,app):
    if opts.qualify_hourly:
        if not qualify_crossings(opts.out,opts.seed,cold=opts.cold):
            raise SystemExit("A crossing was not covered")
        return
    if opts.qualify and not opts.resume and not qualify(opts.out,opts.seed,cold=opts.cold):
        raise SystemExit("Late authorization checks incomplete")
    start = clock()
    meta = dict(pid=os.getpid(),start=start,started=utc(),period=opts.period,continuous=opts.continuous,
                rounds=opts.rounds,first=opts.first,seed=opts.seed,race=opts.race,cold=opts.cold,
                hidden_windows=opts.hidden_windows,
                assessment="incomplete")
    first=opts.first
    if opts.resume:
        old=json.loads((opts.out / "status.json").read_text(encoding="utf8"))
        if any(old[k]!=meta[k] for k in ("period","rounds","first","seed")) or old.get("done"):
            p.error("Incompatible resume state")
        if bool(old.get("cold"))!=opts.cold or bool(old.get("hidden_windows"))!=opts.hidden_windows:
            p.error("Cannot switch recovery modes when resuming a campaign")
        start=old["start"]
        if start>clock():
            p.error("Monotonic clock reset")
        first=old.get("last",first-1)+1
        old.setdefault("restarts",[]).append(dict(pid=os.getpid(),at=utc(),index=first))
        meta=old
    dump(opts.out / "status.json",meta)
    for n in range(first,opts.first+opts.rounds):
        target = start + (n-opts.first)*opts.period if opts.period else clock()
        wait_until(target)
        path = opts.out / f"round-{n:03}.json"
        if path.exists():
            path.rename(path.with_suffix(f".interrupted-{os.getpid()}.json"))
        scenario = schedule(n,opts.seed)
        if opts.cold:
            scenario["cold"]=True
            scenario["hidden_windows"]=opts.hidden_windows
        if opts.continuous and opts.period>=30:
            scenario.update(hold_until=target+opts.period-8,poll_until=target+opts.period-4)
        if (opts.qualify or opts.cold) and scenario["hourly"]:
            scenario["nested"]=True
        if opts.race:
            scenario.update(race=True,count=32,event="stop_queued",hourly=True,reverse=bool(n%2))
        if opts.late_export:
            scenario.update(late_export=True,count=32)
        if opts.reverse_order:
            scenario["reverse"]=not scenario["reverse"]
        try:
            with round_host(scenario) as h:
                row = run_round(h,scenario,path,target+max(26,opts.period-2))
                if scenario.get("nested") or scenario.get("race"):
                    row["crossing_check"]=crossing_check(row)
                row["offset"] = row["start"]-target
                row["gpu_total_used_MiB"] = gpu_used()
                dump(path,row)
                print(n,scenario["event"],"elapsed",round(clock()-target,2),"error",bool(row.get("error")),
                      "workers",row.get("worker_peak"),"M",row.get("M"),"files",len(row["files"]),
                      "numeric",sum("numeric" in s for s in row["sessions"]),flush=True)
            del h
            gc.collect()
            app.processEvents()
        except Exception:
            dump(path.with_suffix(".error.json"),dict(**scenario,error=traceback.format_exc()))
            print(n,"failed",flush=True)
        if opts.hidden_windows:
            app.soak_probe.assert_hidden()
            dump(opts.out/"windows.json",app.soak_probe.results)
        meta.update(last=n,elapsed=clock()-start,updated=utc())
        dump(opts.out / "status.json",meta)
    wait_until(start+opts.rounds*opts.period)
    if opts.endpoint:
        first_row=json.loads((opts.out/f"round-{opts.first:03}.json").read_text(encoding="utf8"))
        wait_until(first_row["start"]+opts.rounds*opts.period)
        scenario=schedule(opts.first+opts.rounds,opts.seed)
        scenario["count"]=2
        with isolated_host() as h:
            end=run_round(h,scenario,opts.out/"endpoint.json",clock()+24)
            meta.update(first_to_last_start=end["start"]-first_row["start"],
                        endpoint_ok=not end.get("error") and sum("numeric" in s for s in end["sessions"])==2)
    from PyQt5.QtCore import QEvent
    app.sendPostedEvents(None,QEvent.DeferredDelete)
    gc.collect()
    app.processEvents()
    app.sendPostedEvents(None,QEvent.DeferredDelete)
    meta.update(done=True,ended=utc(),elapsed=clock()-start)
    dump(opts.out / "status.json",meta)
    from .soak_summary import summary
    report=summary(opts.out)
    meta["assessment"]=report["assessment"]
    meta["violations"]=len(report["violations"])
    dump(opts.out / "validation.json",dict(report,meta=meta))
    dump(opts.out / "status.json",meta)


if __name__=="__main__":
    main()
