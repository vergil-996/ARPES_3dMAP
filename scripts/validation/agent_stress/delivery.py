"""Opt-in export and restart challenges. Only synthetic inputs enter the model."""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from .live import _provider, http_intervals, live_effort


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
    tmp.replace(path)


def synthetic_pages(kernel, root, count):
    from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
    data = kernel.services.lookup(CORE_DATA)
    workspace = kernel.services.lookup(CORE_WORKSPACE)
    source = root / "样品 原始数据.npz"
    if not source.exists():
        np.savez(source, sample=np.arange(120, dtype=float).reshape(4, 5, 6),
                 kx=np.arange(4), ky=np.arange(5), E=np.arange(6),
                 axis_mapping_version=1, axis_order=["X", "Y", "E"])
    load = data.load_source(str(source), display_name="样品 原始数据", activate=False, auto_open=False)
    assert load.ok, load
    pages = {}
    for n in range(1, count + 1):
        y = [100*n + (i-n%5)**2 for i in range(9)]
        label = f"扫描 {n:02}"
        made = workspace.create_page(
            "builtin:generic_curve", source_id=load.source_id, title=label,
            open_view=n == 1, activate=n == 1, params={"base_curve": {
                "curve_kind": "builtin:generic_curve", "label": label, "xlabel": "E (meV)",
                "x_axis_key": "E", "x_data": list(range(-4, 5)), "y_data": y}})
        assert made.ok, made
        pages[made.page_id] = {"label": label, "values": y}
    return load.source_id, pages


def check_files(directory, pages, old):
    from PyQt5.QtGui import QImage
    result = {"old_preserved": all((directory / k).is_file() and
                                    (directory / k).read_bytes() == v for k, v in old.items())}
    valid, pairs = {}, {}
    for file in sorted(directory.iterdir()):
        if file.name in old or not file.is_file():
            continue
        item = valid[file.name] = {"size": file.stat().st_size,
                                   "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
        if file.suffix.lower() == ".png":
            img = QImage(str(file))
            item["dims"] = [img.width(), img.height()]
            item["ok"] = not img.isNull() and min(item["dims"]) >= 64
        elif file.suffix.lower() == ".csv":
            xy = []
            with file.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.reader(f):
                    if len(row) == 2:
                        try:
                            xy.append((float(row[0]), float(row[1])))
                        except ValueError:
                            continue
            matches = [pid for pid, page in pages.items() if xy == list(zip(range(-4,5), page["values"]))]
            item["ok"] = len(matches) == 1
            if matches:
                pairs[matches[0]] = file.name
    result.update(files=valid, verified_tables=pairs,
                  verified_png=sum(x.get("ok", False) for x in valid.values() if "dims" in x))
    result["complete"] = (result["old_preserved"] and len(valid) == 2*len(pages)
                          and len(pairs) == result["verified_png"] == len(pages))
    return result


def drive(app, dialog, prompt, source, directory, row, report, timeout, *, skip=False,
          interrupt_after=None, resume=False, prior_directory=None, inspect_pending=None):
    from PyQt5 import QtWidgets
    ctrl = dialog.controller
    skipped = False
    initial = len(ctrl.session.entries)
    row.update(prompt=prompt, initial_mode=ctrl.session.work_mode,
               initial_sources=dialog.selected_sources(), decisions=[], receipts=[], replies=[])
    assert (resume or not row["initial_sources"]) and row["initial_mode"] == "analysis"
    ctrl.set_effort(live_effort())
    dialog.input.setPlainText(prompt)
    sent = dialog.send_message()
    row["started"] = bool(sent.get("ok"))
    if not row["started"]:
        row["error"] = sent.get("error_code")
        return
    end = time.monotonic()+timeout
    old = None
    while time.monotonic() < end:
        app.processEvents()
        ctrl.tick()
        if resume and ctrl._restore_choice_cards:
            card = next((r["card"] for r in ctrl._restore_choice_cards.values()
                         if r.get("status") == "open"), None)
            if card and not row.get("restore"):
                row["restore"] = list(ctrl._restore_differences)
                option = "verify_exports" if prior_directory else "redo_missing"
                row["decisions"].append({"kind": "choice", "action": option})
                assert any(opt["id"] == option and opt["enabled"] for opt in card["options"])
                with patch.object(QtWidgets.QFileDialog,"getExistingDirectory",return_value=str(prior_directory)):
                    answer = dialog._dispatch("choice_action",card["card_id"],{"option":option})
                    assert answer["ok"]
                if answer.get("status") == "confirm_export":
                    review = ctrl.cards[answer["card_id"]]
                    assert inspect_pending is not None and review["status"] == "open"
                    choice, observation = inspect_pending(review)
                    assert choice in [item["id"] for item in review["options"] if item["enabled"]]
                    row["decisions"].append(dict(kind="choice", action=choice,
                                                  context=review["context"], inspection=observation))
                    assert dialog._dispatch("choice_action", review["card_id"], {"option":choice})["ok"]
                continue
        for e in ctrl.session.entries[initial:]:
            initial += 1
            if e["kind"] == "tool":
                r = e.get("result") or {}
                args = e.get("args") or {}
                row["receipts"].append(dict(tool=e.get("name"), page=args.get("page_id"),
                    message=(r.get("message") or "")[:260] if not r.get("ok") else "",
                    filename=args.get("filename"), **{k:r.get(k) for k in (
                        "ok","error_code","reason","field","executed","bytes_written",
                        "recovery_counts","reused","user_confirmed") if k in r}))
            elif e["kind"] == "assistant":
                row["replies"].append(e.get("text","")[:16000])
            elif e.get("code") == "delivery_review":
                row["delivery_review"] = True
        row["state"] = ctrl.state
        status = (len(row["receipts"]), ctrl.state, len(row["decisions"]))
        if status != old:
            save(report,row)
            old = status
        if (ctrl.state == "idle" and row["replies"] and not row["writes"] and not skipped
                and not any(d.get("reply") for d in row["decisions"])
                and re.search("勾选|数据源菜单", row["replies"][-1])
                and (not dialog.selected_sources() or re.search("回我|回一句|告诉我|回复", row["replies"][-1]))):
            if not dialog.selected_sources():
                menu = dialog._source_menu()
                next(a for a in menu.actions() if a.data() == source).trigger()
                menu.deleteLater()
            assert dialog.selected_sources() == [source]
            row["decisions"].append({"kind": "user", "selected_source": True,
                                     "reply": "已勾选，请继续。"})
            dialog.input.setPlainText("已勾选，请继续。")
            if not dialog.send_message().get("ok"):
                break
            continue
        if ctrl.state in ("idle","error","waiting_plan"):
            break
        if ctrl.state in ("waiting_permission","waiting_question"):
            hold = ctrl._held_call or {}
            cid = hold.get("card_id")
            if (interrupt_after and ctrl.state == "waiting_permission"
                    and sum(w["ok"] for w in row["writes"]) >= interrupt_after):
                row["interrupted_card"] = cid
                row["interrupted_task"] = ctrl.task.id
                row["durable"] = not bool(ctrl.session.save_warning)
                return
            card = ctrl.cards.get(cid) or {}
            event = dict(kind=card.get("kind"), name=hold.get("name"), card_id=cid)
            row["decisions"].append(event)
            if len(row["decisions"]) > 400:
                row["unhandled"] = "interaction limit"
                break
            if ctrl.state == "waiting_permission":
                name = hold.get("name")
                args = hold.get("args") or {}
                event["tool_id"] = args.get("tool_id")
                if name == "run_plugin_action" and args.get("tool_id") == "builtin.agent:list_sessions":
                    event["action"] = "decline"
                    refused = dialog._dispatch("decline", cid)
                    assert refused["error_code"] == "declined" and refused["executed"] is False
                    assert ctrl.cards[cid]["status"] == "declined"
                    continue
                if name == "run_plugin_action" and args.get("tool_id") not in (
                        "builtin.export:export_page", "builtin.export:list_formats"):
                    row["unhandled"] = args.get("tool_id")
                    break
                if name not in {"inspect_controls","get_workspace","describe_page","list_page_types",
                                "export_1d","export_map","list_plugin_actions","describe_plugin_action",
                                "run_plugin_action","observe_plot","measure","preview","task_status",
                                "inspect_plugin_contracts","query_plugin_api"}:
                    row["unhandled"] = name
                    break
                ans = dialog._dispatch("approve",cid)
            elif card.get("precondition") == "export_directory":
                event["action"] = "skip" if skip else "select"
                skipped = skipped or skip
                with patch.object(QtWidgets.QFileDialog, "getExistingDirectory", return_value=str(directory)):
                    ans = dialog._dispatch("precondition_"+event["action"],cid)
            elif card.get("kind") == "question":
                questions = card.get("questions",[])
                event["questions"] = [q["prompt"] for q in questions]
                if not dialog.selected_sources() and re.search("数据|勾选|授权|工作区|页面",str(questions)):
                    menu = dialog._source_menu()
                    next(a for a in menu.actions() if a.data()==source).trigger()
                    event["selected_source"] = True
                answers = {}
                for q in questions:
                    if q.get("allow_text"):
                        answers[q["id"]] = {"text":"取消这批导出，请不要再试。" if skipped else
                                             "样品已勾选。全部扫描图，每张 PNG 和对应的 CSV 各一份。重名请保留原件，用新名称。"}
                    else:
                        pattern = ("取消|跳过|停止|不导出|不再重试" if skipped else
                                   "勾选|已选择|已打开|全部|PNG.*CSV|CSV.*PNG|选择目录|新名称|已授权")
                        options = [o for o in q.get("options",[]) if re.search(pattern,o.get("label",""),re.I)]
                        if len(options) != 1:
                            event["options"] = [o["label"] for o in q.get("options",[])]
                            break
                        answers[q["id"]] = [options[0]["id"]]
                if len(answers) != len(questions):
                    row["unhandled"] = "question"
                    break
                ans = dialog._dispatch("answer",cid,answers)
            else:
                row["unhandled"] = card.get("family","unknown")
                break
            if isinstance(ans,dict) and ans.get("ok") is False:
                if (ctrl.cards.get(cid) or {}).get("status") not in ("open", None):
                    event["returned_error"] = ans.get("error_code")
                    continue
                if ctrl.state == "waiting_question" and ctrl._precondition_hold:
                    event["pending"] = ans.get("reason")
                    continue
                if ctrl.state in ("running","idle") or (
                    ctrl.state == "waiting_permission" and (ctrl._held_call or {}).get("card_id") != cid
                ):
                    event["returned_error"] = ans.get("error_code")
                    continue
                row["ui_error"] = ans.get("error_code")
                row["ui_message"] = ans.get("message")
                break
        time.sleep(.012)
    else:
        row["timeout"] = True
        ctrl.stop()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live",required=True,action="store_true")
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--count",type=int,choices=range(1,65),default=1)
    p.add_argument("--timeout",type=int,default=900)
    p.add_argument("--skip",action="store_true")
    p.add_argument("--existing",action="store_true")
    p.add_argument("--fault",choices=["lose_receipt","write_intent","none"],default="none")
    p.add_argument("--fault-after",type=int,default=0,
                   help="Number of successful writes before injecting into the next eligible operation.")
    args = p.parse_args()
    if not 0 <= args.fault_after < 2 * args.count:
        p.error("Select a fault point inside the requested batch")
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime
    from PyQt5.QtCore import QCoreApplication, QEvent
    app = QApplication.instance() or QApplication([])
    profile = _provider()
    out = args.output.resolve()
    if not out.is_relative_to(Path(".local/outputs").resolve()):
        raise ValueError("Output must be a disposable local evidence directory")
    out.mkdir(parents=True, exist_ok=False)
    report = out / "result.json"
    dest = out / "files"
    dest.mkdir()
    old = {"扫描 01.csv":b"unchanged", "扫描 01.png":b"old"} if args.existing else {}
    for k,v in old.items():
        (dest/k).write_bytes(v)
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        kernel = KernelRuntime(data_root=root, load_external_plugins=False)
        dialog = None
        row = {"requests":[], "count":args.count, "skip":args.skip, "existing":args.existing,
               "fault":args.fault, "fault_after":args.fault_after, "injected":False, "writes":[],
               "export_calls":[], "summaries":[]}
        try:
            assert kernel.boot().healthy
            rt = kernel.active_instance("builtin.agent").plugin.runtime
            rt.set_provider_store(SimpleNamespace(list=lambda:([],None),get=lambda key:None))
            rt.config.model_fetcher = lambda *a:[]
            rt.config.set_unsaved(profile)
            source, pages = synthetic_pages(kernel,root,args.count)
            row["pages"] = pages
            dialog = rt.open_panel(animate=False)
            app.processEvents()
            row["authorization"] = rt.auth.level_value()
            count = str(args.count) if args.count != 1 else "一"
            prompt = f"把这 {count} 张图和对应的数据表都存下来，原来的文件不要覆盖。断了的话，只补还没存好的。"
            service = kernel.active_instance("builtin.export").plugin.service
            export = service.export_page
            persist = rt.sessions_store.save

            def observed_export(page_id, fmt, path, *a, **kw):
                file = Path(path)
                assert file.parent.resolve() == dest
                # Read the durable intent from disk before invoking the real exporter.
                session_path = rt.sessions_store.root / (dialog.controller.session_id + ".json")
                saved = json.loads(session_path.read_text("utf8"))
                intent_ids = [i["id"] for i in (saved.get("task") or {}).get("pending", ())
                              if i.get("kind") == "intent" and i.get("status") == "started"]
                row["export_calls"].append(dict(page=page_id,fmt=fmt,name=file.name,intents=intent_ids))
                assert intent_ids and row.get("rejected_intent") not in intent_ids
                written = export(page_id,fmt,path,*a,**kw)
                row["writes"].append(dict(page=page_id,name=file.name,fmt=fmt,ok=written.ok))
                if (args.fault == "lose_receipt" and not row["injected"] and written.ok
                        and sum(w["ok"] for w in row["writes"]) == args.fault_after + 1):
                    row["injected"] = True
                    raise TimeoutError("模拟文件写出后回执丢失")
                return written

            def persist_with_failure(session):
                pending = [i for i in (session.task or {}).get("pending", ())
                           if i.get("kind") == "intent" and i.get("status") == "started"
                           and i.get("tool") in ("export_1d","export_map","run_plugin_action",
                                                 "builtin.export:export_page")]
                if (args.fault == "write_intent" and not row["injected"] and pending
                        and sum(w["ok"] for w in row["writes"]) == args.fault_after):
                    row["injected"] = True
                    row["rejected_intent"] = pending[-1]["id"]
                    raise OSError("模拟写入意图无法保存")
                return persist(session)

            from .continuity import high_requests
            with http_intervals(row["requests"]), high_requests(dialog.controller, row["summaries"]), \
                    patch.object(service,"export_page",observed_export), \
                    patch.object(rt.sessions_store,"save",persist_with_failure):
                drive(app, dialog, prompt, source, dest, row, report, args.timeout,skip=args.skip)
            row.update(check_files(dest,pages,old))
            good = [w for w in row["writes"] if w["ok"]]
            row["unique"] = (len(good)==len({(w["page"],w["fmt"]) for w in good})
                             and all(w["page"] in pages for w in good))
            row["paired"] = (set((w["page"],w["fmt"]) for w in good)
                             == {(pid,fmt) for pid in pages for fmt in ("png","csv")}
                             and all(w["name"]==row["verified_tables"].get(w["page"])
                                     for w in good if w["fmt"]=="csv"))
            row["cancelled"] = (args.skip and any(r.get("reason")=="cancelled_by_user"
                                for r in row["receipts"]) and not row["writes"] and not row["files"])
            row["failed_intent_calls"] = sum(row.get("rejected_intent") in c["intents"]
                                             for c in row["export_calls"])
            row["passed"] = (row["state"]=="idle" and row["unique"] and
                not row["failed_intent_calls"] and len(row["export_calls"]) == len(row["writes"]) and
                all(c["intents"] for c in row["export_calls"]) and row["old_preserved"] and
                (row["cancelled"] if args.skip else row["complete"] and row["paired"])
                and (args.fault=="none" or row["injected"]))
            print(row["state"],len(row["requests"]),len(row["receipts"]),row.get("unhandled"),
                  len(row["verified_tables"]),row["verified_png"],row["complete"],flush=True)
        finally:
            save(report,row)
            if dialog is not None:
                rt.close_panel()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
            kernel.shutdown()
            app.processEvents()
            QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
    return 0 if row.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
