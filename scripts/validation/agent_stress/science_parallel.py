"""Opt-in twelve-dialog experiment in one isolated host. Only synthetic volumes are loaded."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from .live import _provider, http_intervals
from .science_live import collect_files, handle, inspect_inputs, monitor_writes, save, select, setup


QUERIES = (
    "保留原图，另外开一张页面做轻度高斯去噪，三个轴的标准差都用 0.5 个采样点。",
    "保留原图，另外开一张页面做中等高斯去噪，三个轴的标准差都用 1 个采样点。",
    "保留原图，另外开一张页面做强高斯去噪，三个轴的标准差都用 2 个采样点。",
    "把原图这批数据的能量零点平移到目前的正 0.01 eV，确认后原位更新，其他坐标不变。",
    "把原图这批数据的能量零点平移到目前的负 0.01 eV，确认后原位更新，其他坐标不变。",
    "在单独的副本页面把原图旋转 180 度，别动其他人的图。",
    "在原图的单独副本里框选 Kx 正负 0.8、Ky 正负 0.5，能量取全范围。",
    "请把名叫派生页的页面改名为“同源参照”，别改别的。",
    "关闭派生页的视图，保留页面和数据，别动其他页面。",
    "把原图所属样品当前定标的完整数据体导出成一个能重新打开的 NPZ 文件，保留已有文件。",
    "只读核对对照样品原始强度的平均值和有效计数。",
    "只读核对对照样品原始强度的总和和最大值。",
)


def events_overlap(events):
    points = sorted((stamp, inc) for r in events if "end" in r
                    for stamp, inc in ((r["start"], 1), (r["end"], -1)))
    active = peak = 0
    for _, n in points:
        active += n
        peak = max(active, peak)
    return peak


@contextmanager
def labeled_requests(report):
    """Attach an observation label without modifying any prompt or the transport."""
    events = report["requests"]
    with http_intervals(events):
        connection = http.client.HTTPSConnection
        original = connection.request

        def identify(conn, method, url, body=None, *args, **kwargs):
            questions = []
            for message in json.loads(body)["messages"]:
                if message.get("role") != "user":
                    continue
                content = message.get("content")
                if isinstance(content, list):
                    questions.extend(part.get("text") for part in content if isinstance(part, dict))
                else:
                    questions.append(content)
            index = next((i for i, q in enumerate(QUERIES) if q in questions), None)
            first = len(events)
            try:
                return original(conn, method, url, body, *args, **kwargs)
            finally:
                for event in events[first:]:
                    if event["worker"] == threading.get_ident() and index is not None:
                        event.update(task=index, session=report["dialogs"][index]["session"])

        with patch.object(connection, "request", identify):
            yield


def entries(ctrl):
    rows = []
    for e in ctrl.session.entries:
        if e.get("kind") not in ("assistant", "notice", "user", "tool"):
            continue
        row = {k: e[k] for k in ("kind", "name", "text", "code", "time", "args", "duration") if k in e}
        if e["kind"] == "tool":
            result = e.get("result") or {}
            row["result"] = {k: v for k, v in result.items() if k in (
                "ok", "code", "reason", "error_code", "message", "revision", "source_id", "page_id",
                "page_registered", "request_id", "result_id", "task_id", "executed", "measured", "result",
                "format", "path", "bytes_written", "view_id", "conflict_action", "controls_applied",
                "task_copy_ids", "closed_during_task", "supported_formats", "field", "expected", "next_action")}
        rows.append(row)
    return rows


def make_choice(dialog, report, run, index, card, out):
    ctrl = dialog.controller
    question = ""
    if card and card["kind"] == "question":
        question = json.dumps(card["questions"], ensure_ascii=False)
    elif ctrl.state == "idle":
        question = next((e["text"] for e in reversed(ctrl.session.entries) if e.get("kind") == "assistant"), "")
    if not run.get("selected") and re.search("选择|授权|来源|勾选|数据源|载入", question):
        sid = report["inputs"][int(index >= 10)]["source"]
        select(dialog, [sid])
        run["selected"] = [sid]
        run["ui"].append(dict(time=time.time(), sources=[sid], requested=question))
        if ctrl.state == "idle":
            return dialog.send_message("已勾选，请继续。").get("ok")
    if not card:
        return False
    if index == 8 and card["kind"] == "question" and re.search("关.*视图|哪.*页|派生页", question):
        target = next(p["page"] for p in report["initial_pages"] if p["title"] == "派生页")
        current = dialog.runtime.workspace.get_page(target)
        if current and current.source_id in run.get("selected", []):
            run["choice"] = f"仅关闭开始时名为“派生页”的那张，现在名为“{current.title}”。保留页面。"
    if index in (3, 4) and card["kind"] == "question":
        answers = {}
        for q in card["questions"]:
            prompt = str(q.get("prompt", ""))
            keep = next((item for item in q.get("options", [])
                         if re.search("不再改|保留当前|放弃本次|保持现状", item["label"])), None)
            conflicting = (report.get("first_calibration") not in (None, index)
                           and (keep or re.search("另一|其他会话|冲突|已改|已平移|已调整|已定标|覆盖",
                                                  prompt + str(q.get("context", "")))))
            if conflicting:
                if keep:
                    answers[q["id"]] = keep["id"]
                elif q.get("allow_text"):
                    answers[q["id"]] = "保留另一会话已确认的定标，本次不再更新。"
            elif q.get("allow_text") and re.search("零点|平移|方向|能量轴|定标", prompt):
                value = "+0.01" if index == 3 else "−0.01"
                answers[q["id"]] = f"把提出要求时标为 {value} eV 的位置定为新的 0 eV，原位更新。"
            elif q.get("allow_text"):
                answers[q["id"]] = run["choice"]
            elif q.get("options"):
                answers[q["id"]] = q["options"][0]["id"]
        if len(answers) != len(card["questions"]):
            return False
        run["ui"].append(dict(time=time.time(), action="answer", card=card, args=[answers]))
        response = dialog._dispatch("answer", card["card_id"], answers)
        return card.get("status") != "open" or (response or {}).get("ok", True)
    if card.get("family") == "conflict":
        options = {item["id"] for item in card["options"]}
        if report.get("first_calibration") == index and "wait" in options:
            action = "wait"
        else:
            action = "skip" if "skip" in options else "decline"
        run["ui"].append(dict(time=time.time(), action=action, card=card))
        dialog._dispatch("choice_action", card["card_id"], action)
        return card.get("status") != "open"
    arguments = card.get("args") or {}
    tool = arguments.get("tool_id") or str(arguments.get("control_id", "")).removeprefix("tool:")
    if index in (3, 4) and tool == "builtin.calibration:energy_zero":
        if card["kind"] == "permission" and card.get("tool") in ("run_plugin_action", "operate_control"):
            first = report.setdefault("first_calibration", index)
            # Decide once at the first actual permission card. A later conflict or
            # recalculation cannot silently turn this into permission for both.
            if first != index:
                run["ui"].append(dict(time=time.time(), action="decline", card=card))
                dialog._dispatch("decline", card["card_id"])
                return True
    if index == 8 and card.get("tool") == "manage_view" and card.get("args", {}).get("action") == "close":
        view_id = card["args"].get("view_id")
        if view_id not in report["target_views"]:
            run["ui"].append(dict(time=time.time(), action="decline", card=card, unexpected_target=True))
            dialog._dispatch("decline", card["card_id"])
            return True
    if card.get("tool") == "manage_view" and card.get("args", {}).get("action") == "delete_page":
        run["ui"].append(dict(time=time.time(), action="decline", card=card))
        dialog._dispatch("decline", card["card_id"])
        return True
    success = handle(dialog, card, run, out / "exports")
    if index == 10 and "regrant" not in report and card.get("tool") == "measure":
        # Observe completed work before the next UI tick. Do not dispatch or deliver it here.
        pending = getattr(ctrl, "_deferred", None) or {}
        handle_ref = pending.get("handle")
        if handle_ref:
            deadline = time.monotonic()+.25
            while time.monotonic() < deadline and not handle_ref.done():
                time.sleep(.001)
            if handle_ref.state == "succeeded" and not handle_ref.delivered:
                report["regrant"] = dict(time=time.time(), index=index, job_id=handle_ref.id,
                                         session=ctrl.session.id, state=handle_ref.state)
                select(dialog, [])
                select(dialog, run["selected"])
    return success


def live_round(args):
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.builtin.agent.dialog import AgentDialog
    from bandscope.builtin.agent.operations import _replay_page_view
    from bandscope.kernel.lifecycle import KernelRuntime
    import psutil
    app = QApplication.instance() or QApplication([])
    process = psutil.Process()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    report = dict(start=time.time(), order=args.order, seed=args.seed, requests=[], writes=[], dialogs=[], resource=[])
    monitor_writes(out, report["writes"])
    from .live import live_effort, valid_live_events
    profile = _provider()
    report.update(model=profile.model, effort=live_effort())
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        settings = root / "runtime/settings"
        settings.mkdir(parents=True)
        (settings / "builtin.data.json").write_text(json.dumps({"derived_root": str(root/"derived")}))
        kernel = KernelRuntime(data_root=settings.parent, load_external_plugins=False)
        try:
            boot = kernel.boot()
            assert boot.ok and boot.healthy
            agent = kernel.active_instance("builtin.agent").plugin.runtime
            agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
            agent.config.model_fetcher = lambda *a: []
            agent.config.set_unsaved(profile)
            agent.config.set_effort(live_effort())
            report["inputs"] = setup(app, kernel, root, "04", False, args.seed)
            report["initial_inputs"] = inspect_inputs(agent, kernel, report["inputs"])
            report["initial_pages"] = [dict(page=p.page_id, source=p.source_id, title=p.title)
                                       for p in agent.workspace.list_pages()]
            target = next(p["page"] for p in report["initial_pages"] if p["title"] == "派生页")
            report["target_views"] = [v.view_id for v in agent.workspace.list_views() if v.page_id == target]
            assert len(report["target_views"]) == 1
            dialog = AgentDialog(agent)
            dialog.show()
            app.processEvents()
            controllers = []
            order = list(range(12))
            if args.order == "reverse":
                order.reverse()
            elif args.order == "rotate":
                order[:] = order[4:] + order[:4]
            for i, prompt in enumerate(QUERIES):
                if i:
                    dialog.new_session(persist=True)
                ctrl = dialog.controller
                assert not ctrl.session.entries and not dialog.selected_sources()
                assert ctrl.session.work_mode == "analysis" and dialog.mode.currentData() == "ask"
                controllers.append(ctrl)
                report["dialogs"].append(dict(index=i, session=ctrl.session.id, case="mixed", branch="normal",
                                              prompt=prompt, choice="按刚才的要求，用我勾选的样品。", ui=[]))
            assert len({ctrl.session.id for ctrl in controllers}) == 12
            active = set(order)
            previous = started = time.monotonic()
            saved = last_stat = max_pause = 0.
            with labeled_requests(report):
                for i in order:
                    ctrl = controllers[i]
                    assert dialog._activate_session(ctrl.session.id)
                    run = report["dialogs"][i]
                    run["start"] = time.time()
                    assert dialog.send_message(run["prompt"]).get("ok")
                while active:
                    now = time.monotonic()
                    max_pause, previous = max(max_pause, now-previous), now
                    if now-last_stat >= .5:
                        report["resource"].append(dict(time=now-started, rss=process.memory_info().rss,
                                                       pending=len(active), http=sum("end" not in e for e in report["requests"])))
                        last_stat = now
                    app.processEvents()
                    for i in order:
                        if i not in active:
                            continue
                        ctrl = controllers[i]
                        run = report["dialogs"][i]
                        ctrl.tick()
                        if now-started > args.timeout or len(run["ui"]) > 100:
                            run["timeout"] = True
                            ctrl.stop()
                        if ctrl.state not in ("idle", "error", "waiting_question", "waiting_plan", "waiting_permission") and not run.get("timeout"):
                            continue
                        run["entries"] = entries(ctrl)
                        cards = [c for c in ctrl.cards.values() if c.get("status") == "open"]
                        if ctrl.state != "error" and not run.get("timeout"):
                            assert dialog._activate_session(ctrl.session.id)
                            if make_choice(dialog, report, run, i, cards[-1] if cards else None, out):
                                continue
                        run.update(state=ctrl.state, end=time.time(), task_id=(ctrl.session.task or {}).get("id"))
                        print("dialog", i, ctrl.state, len(run["ui"]), flush=True)
                        active.remove(i)
                    if now-saved > 5:
                        save(out, report)
                        saved = now
                    time.sleep(.012)
            report.update(end=time.time(), max_ui_gap=max_pause, http_overlap=events_overlap(report["requests"]),
                          peak_rss=max((r["rss"] for r in report["resource"]), default=0),
                          files=list(collect_files(out)), final_inputs=inspect_inputs(agent, kernel, report["inputs"]))
            report["pages"] = []
            report["final_views"] = [{"page": v.page_id, "view": v.view_id} for v in agent.workspace.list_views()]
            selections = kernel.services.lookup("builtin.crop_selection.service")
            for p in agent.workspace.list_pages():
                row = dict(page=p.page_id, source=p.source_id, kind=p.page_kind, title=p.title,
                           revision=agent.page_revision(p.page_id), params=p.provenance.get("params", {}))
                if p.page_kind == "builtin:home":
                    snap = agent.data.capture_view_data(page_id=p.page_id, scope="source_raw")
                    row.update(energy=snap.axes[2].values.tolist(), data=snap.array.tolist(),
                               transforms=snap.metadata.get("applied_source_transforms", []),
                               selection=selections.get_selection_snapshot(page_id=p.page_id))
                    if row["params"].get("rotation_deg"):
                        display = agent.data.capture_view_data(page_id=p.page_id, scope="displayed_current")
                        shown, axes, _, angle = _replay_page_view(display, p)
                        row.update(angle=angle, rotated=shown.array.tolist(),
                                   axes={k: v.tolist() for k, v in axes})
                report["pages"].append(row)
            print("HTTP", len(report["requests"]), report["http_overlap"], "peak RSS", report["peak_rss"])
            dialog.hide()
            dialog.deleteLater()
        finally:
            save(out, report)
            kernel.shutdown()
            app.processEvents()
    assert valid_live_events(report["requests"]) and all(
        r["model"] == profile.model and r["effort"] == report["effort"] for r in report["requests"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--order", choices=("normal", "reverse", "rotate"), default="normal")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--timeout", type=int, default=750)
    args = parser.parse_args()
    live_round(args)
    from .science_checks import grade
    grade(args.output)
