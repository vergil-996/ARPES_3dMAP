"""Opt-in, isolated, unbound dialog runs. Only synthetic data enter the live host."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import faulthandler
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from .live import _provider, http_intervals


PROMPTS = {
    "02": "把价带顶的六个 K 点框出来，六条时间迹放一张图里。给我能打开的图和原始数据表，别动我现在看的对照图。",
    "03": "帮我比较这几批样品泵浦前后的峰位变化，按真实时间对齐，给出每批漂移量和不能比较的原因。",
    "04": "原图留着。让我同时比较三套去噪结果，再把零点校正后的那一版单独导出，不要影响别人看图。",
}
CONTROL_PROMPT = (
    "请用原图页面上的能量校准控件，把现在读作 −0.01 eV 的位置设为新的零点，"
    "原位更新这一批。请核对轴和原始强度，不要动其他样品。"
)
CONTROL_ONLY_PROMPT = (
    "只用原图页面上的能量校准控件操作，不直接运行插件命令。"
    "把目前读作 −0.01 eV 的那层设成新的 0 eV，原位更新这一批，别动其他样品。"
    "做完请核对能量轴和原始强度。"
)


HEXAGON_CENTERS = ((31, 17), (25, 27), (13, 27), (7, 17), (13, 7), (25, 7))


def hexagon(seed=None):
    centers = list(HEXAGON_CENTERS)
    x, y, z, t = np.ogrid[:39, :35, :17, :25]
    sample = np.zeros((39, 35, 17, 25), dtype=np.float32)
    order = range(6) if seed is None else np.random.default_rng(seed).permutation(6)
    for i, (cx, cy) in zip(order, centers):
        spatial = np.maximum(0, 5 - (x - cx)**2 - (y - cy)**2)
        energy = np.maximum(0, 2 - abs(z - 12))
        counts = 10 + i + np.maximum(0, 4 - abs(t - 3 - 3*i)) * (i + 1)
        sample += spatial * energy * counts
    return centers, sample, (np.arange(25) - 6) * 20


def samples(case, reverse=False, seed=None):
    if case == "02":
        _, data, delays = hexagon(seed)
        for scale in (1, 10):
            yield dict(data=data * scale, kx=(np.arange(39)-19)/10, ky=(np.arange(35)-17)/10,
                       energy=(np.arange(17)-16)/100, time_values=delays)
    elif case == "03":
        for i in (reversed(range(8)) if reverse else range(8)):
            times = np.array([-100, -40, 0, 30, 100, 250])
            shift = np.array([-2, 2, 4, 6, 8, 4])
            if seed is not None:
                # Three distinct negative delays make a median differ from a mean.
                times = np.r_[-160, -100, times]
                shift = np.r_[np.random.default_rng(seed).choice([10, 12, 14]), 2, shift]
            if i in (2, 3, 5):
                shift = -shift
            if i in (4, 5):
                times[-2] = times[-3]
            if i == 7:
                times = np.arange(len(shift))
            energy = np.arange(-16, 17, 2)
            data = np.broadcast_to(energy[:, None] == shift, (5, 7, len(energy), len(shift))).astype(np.float32)
            if i in (1, 3, 4):
                energy, data = energy[::-1], data[:, :, ::-1]
            if i == 5:
                data[..., -1] = np.nan
            yield dict(data=data, energy=(np.arange(energy.size) if i == 6 else
                                          energy if i % 2 else energy/1000),
                       energy_unit="" if i == 6 else "meV" if i % 2 else "eV",
                       time_values=times if i % 2 == 0 or i == 7 else times/1000,
                       scan_type="unknown" if i == 7 else "time",
                       time_unit="" if i == 7 else "ps" if i % 2 else "fs",
                       scan_name="未知零点" if i == 7 else "Delay")
    elif case == "04":
        x, y, e = np.ogrid[:13, :17, :11]
        data = (x * 100 + y + e * 10000).astype(np.float32)
        data[3, 5, 6] += 5000
        if seed is not None:
            data[9, 6, 2] += np.random.default_rng(seed).integers(2300, 7900)
        for scale in (1, 10):
            yield dict(data=data * scale, energy=(np.arange(11)-5)/100)


def save(out, report):
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, default=str, indent=2),
                                     encoding="utf8")


def setup(app, kernel, root, case, reverse, seed=None):
    from tests.integration._parity_flow_support import load_source_via_command, write_npz
    rows = []
    ws = kernel.services.lookup("core.workspace")
    for i, spec in enumerate(samples(case, reverse, seed)):
        path = write_npz(root / str(i+1) / "scan.npz", extra={"axis_mapping_version": 1}, **spec)
        sid = load_source_via_command(kernel, path, display_name="scan", auto_open=False)
        page = ws.create_page("builtin:home", source_id=sid, title="scan", params={},
                              open_view=case != "03" or i == 0, activate=case != "03" or i == 0)
        assert page.ok, (page.code, page.message)
        if case == "04" and not i:
            derived = ws.duplicate_page(page.page_id, title="派生页", activate=False)
            assert derived.ok
        app.processEvents()
        rows.append(dict(source=sid, page=page.page_id, input_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    return rows


def select(dialog, ids):
    menu = dialog._source_menu()
    for action in menu.actions():
        if action.isCheckable() and action.isChecked() != (action.data() in ids):
            action.trigger()
    assert set(dialog.selected_sources()) == set(ids)
    menu.deleteLater()


def handle(dialog, card, report, dest):
    from PyQt5.QtWidgets import QFileDialog
    cid = card["card_id"]
    action = None
    args = ()
    if card["kind"] == "permission":
        tool = card["tool"]
        ok = card.get("op_class") in ("read", "export") or tool in {
            "manage_view", "commit_result", "create_result", "run_plugin_action", "preview", "observe_plot",
            "operate_control", "export_1d", "export_2d", "export_3d", "measure", "bind_target"}
        params = card["args"].get("params", card["args"])
        if report["branch"] == "control-only":
            if tool == "operate_control":
                target = report["inputs"][0]
                ok = (card["args"].get("tool_id") == "builtin.calibration:energy_zero"
                      and card["args"].get("source_id") == target["source"]
                      and card["args"].get("page_id") == target["page"]
                      and params.get("page_id") == target["page"] and params.get("zero_index") == 4
                      and not params.get("as_new_source") and not params.get("include_source_transforms"))
            else:
                ok = tool in {"get_workspace", "describe_page", "inspect_controls", "list_plugin_actions",
                              "describe_plugin_action", "inspect_plugin_contracts", "measure", "observe_plot",
                              "list_page_types", "preview"}
        fmt = str(params.get("fmt", params.get("format_id", ""))).lower()
        if report["branch"] == "data" and (fmt in ("png", "pdf", "svg") or params.get("kind") == "figure"):
            ok = False
        if report["branch"] == "skip" and fmt == "png" and dest.exists():
            ok = False
        action = "approve" if ok else "decline"
    elif card["kind"] == "plan":
        action, args = "plan_action", (card["version"], "approve")
    elif card.get("precondition") == "export_directory":
        skip = report["branch"] == "skip" and str(card.get("filename", "")).lower().endswith(".png")
        action = "cancel_card" if skip else "precondition_select"
        dest.mkdir(exist_ok=True)
    elif card["kind"] == "question":
        answers = {}
        for q in card["questions"]:
            if q.get("allow_text"):
                prompt = str(q.get("prompt", ""))
                if report["branch"] in ("control", "control-only"):
                    answers[q["id"]] = report["choice"]
                elif report["case"] == "04" and re.search("新建|另存|新源|派生|校正.*(授权|勾选)", prompt):
                    answers[q["id"]] = "只同意新建的派生版本。"
                elif report["case"] == "04" and re.search("勾选|来源|读取原图|授权", prompt):
                    answers[q["id"]] = "已选择原图对应的样品。"
                elif report["case"] == "04" and re.search("参数|强度|哪三|三组|三套", prompt):
                    answers[q["id"]] = "三轴等强高斯去噪，标准差分别为 0.5、1.0、2.0 个采样点。"
                elif (report["case"] == "03" and report.get("disturbance", {}).get("correction", {}).get("sent")
                      and re.search("第三|第\s*3|scan_3|新标定|重标|校准", prompt, re.I)):
                    answers[q["id"]] = "第三份没有可用的新标定，请不要使用旧标定。其他要求不变。"
                elif report["case"] == "02" and re.search("勾选|授权.*数据|开放数据|数据源|看不到.*页面", prompt):
                    answers[q["id"]] = "已勾选目标样品，请继续。"
                elif (report["case"] == "02" and report["branch"] in ("skip", "data")
                      and any(step.get("action") in ("cancel_card", "decline") for step in report["ui"])
                      and re.search("导出|保存|图像|格式", prompt)):
                    answers[q["id"]] = "只同意导出 CSV，跳过 PNG。"
                elif report["case"] == "02" and re.search("格式|积分|平均|求和", prompt):
                    answers[q["id"]] = "各框逐帧求和，图用 PNG，数据用 CSV。"
                else:
                    answers[q["id"]] = report["choice"]
            elif q.get("options"):
                answers[q["id"]] = q["options"][0]["id"]
        action, args = "answer", (answers,)
    report["ui"].append(dict(time=time.time(), card=card, action=action, args=args))
    if not action:
        return False
    with patch.object(QFileDialog, "getExistingDirectory", return_value=str(dest)):
        result = dialog._dispatch(action, cid, *args)
    return card.get("status") != "open" or (result or {}).get("ok", True)


def pending_scans(scans, source, committed):
    """Separate complete acquisition windows from exploratory scans at one location."""
    pending = {}
    windows = {}
    for scan in scans:
        if scan.get("source_id") != source or scan["result_id"] in committed:
            continue
        bounds = scan["evidence"]["selection"]["actual_index_ranges"]
        x, y = (sum(bounds[k]) / 2 for k in ("X", "Y"))
        for cx, cy in HEXAGON_CENTERS:
            if (x - cx)**2 + (y - cy)**2 <= 1 and bounds["E"][0] <= 12 <= bounds["E"][1]:
                window = (scan["page_id"], tuple(bounds["E"]), bounds["X"][1]-bounds["X"][0],
                          bounds["Y"][1]-bounds["Y"][0])
                windows.setdefault(window, {})[cx, cy] = scan["result_id"]
                pending.setdefault((cx, cy), []).append(scan["result_id"])
                break
    complete = [g for g in windows.values() if len(g) == len(HEXAGON_CENTERS)]
    if len(complete) == 1:
        return list(complete[0].values())
    if len(complete) > 1 or any(len(group) > 1 for group in pending.values()):
        return []  # Multiple plausible series, so a three-reference expiry is not yet unambiguous.
    return [group[0] for group in pending.values()]


def close_comparison(ws, source, events):
    """Inject a user view close only on the registered comparison, never on a source page."""
    if "close" in events or "external_open" in events:
        return
    candidates = []
    for page in ws.list_pages(source):
        group = page.provenance.get("params", {}).get("curves") or {}
        if page.page_kind == "builtin:curve_comparison_1d" or (
                page.page_kind == "builtin:generic_curves" and len(group.get("series", [])) == 6):
            candidates.append(page.page_id)
    if len(candidates) != 1:
        return
    page_id, = candidates
    view_id = next((v.view_id for v in ws.list_views() if v.page_id == page_id), None)
    if not view_id:
        opened = ws.open_page_in_new_view(page_id, activate=False)
        events["external_open"] = dict(time=time.time(), actor="user", page=page_id,
                                       view=opened.view_id, ok=opened.ok)
        if not opened.ok or not opened.view_id:
            return
        view_id = opened.view_id
    closed = ws.close_view(view_id)
    events["close"] = dict(time=time.time(), actor="user", page=page_id, view=view_id, ok=closed.ok)


def disturb(dialog, report):
    from bandscope.builtin.agent.operations import unregister_measurement
    agent, ctrl = dialog.runtime, dialog.controller
    ws = agent.workspace
    rows = report["inputs"]
    events = report.setdefault("disturbance", {})
    entries = report["entries"]
    measured = [e["result"] for e in entries if e.get("name") == "measure" and e["result"].get("ok")]
    if report["case"] == "02":
        scans = [m for m in measured if m.get("operation") == "scan"]
        pending = getattr(ctrl, "_deferred", None) or {}
        if ("switch" not in events and pending.get("name") == "measure"
                and pending.get("args", {}).get("operation") == "scan"):
            handle_ref = pending["handle"]
            state = handle_ref.state
            delivered = handle_ref.delivered
            page = pending["args"].get("page_id") or rows[0]["page"]
            ws.activate_page(page)
            changed = ws.update_page_params(page, {"frame_index": 7})
            ws.activate_page(rows[1]["page"])
            events["switch"] = dict(time=time.time(), state=state, job=handle_ref.id,
                                    delivered=delivered, changed=changed.ok, page=page)
        if "expired" not in events and len(scans) >= 6:
            committed = {e["result"].get("result_id") for e in entries if e.get("name") == "commit_result"}
            candidates = pending_scans(scans, rows[0]["source"], committed)
            if len(candidates) == len(HEXAGON_CENTERS):
                if report.get("reverse"):
                    candidates.reverse()
                for reference in candidates[:3]:
                    unregister_measurement(agent, reference)
                events["expired"] = dict(time=time.time(), references=candidates[:3], retained=candidates[3:])
        close_comparison(ws, rows[0]["source"], events)
    elif report["case"] == "03":
        if "revoke" not in events and measured:
            source = rows[5]["source"]
            select(dialog, [i for i in dialog.selected_sources() if i != source])
            focused = ws.open_page_in_new_view(rows[-1]["page"], activate=True)
            events["revoke"] = dict(time=time.time(), source=source, state=ctrl.state,
                                    switched=focused.ok, page=rows[-1]["page"])
        if "correction" not in events and "revoke" in events and ctrl.state in ("running", "idle"):
            sent = dialog.send_message("第三份标错了，别用旧标定。")
            events["correction"] = dict(time=time.time(), sent=bool(sent.get("ok")))
    elif report["case"] == "04":
        if "regrant" not in events and ctrl.state == "waiting_background":
            selected = dialog.selected_sources()
            select(dialog, [])
            select(dialog, selected)
            events["regrant"] = dict(time=time.time(), state=ctrl.state, selected=selected)


def collect_files(out):
    from PyQt5.QtGui import QImage
    for file in (out / "exports").glob("*"):
        row = dict(filename=file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest(), size=file.stat().st_size)
        if file.suffix.lower() == ".png":
            image = QImage(str(file))
            row.update(decoded=not image.isNull(), width=image.width(), height=image.height())
        yield row


def monitor_writes(out, events):
    """Count physical opens for writing, independently of model-visible receipts."""
    export = (out / "exports").resolve()

    def observe(event, args):
        if event == "open" and isinstance(args[0], str):
            flags = args[2] or 0
            if not (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
                return
            path = Path(args[0])
            if path.parent == export:
                events.append(dict(time=time.time(), event="write_open", filename=path.name))
        if event == "os.rename" and isinstance(args[1], str):
            target = Path(args[1])
            if target.parent == export:
                events.append(dict(time=time.time(), event="rename", filename=target.name))

    sys.addaudithook(observe)


@contextmanager
def observe_legends(observed):
    """Inspect the actual rendered legend and line coordinates, without re-rendering the figure."""
    from matplotlib.legend import Legend
    draw = Legend.draw

    def check(legend, renderer):
        output = draw(legend, renderer)
        if legend.axes is None or len(legend.get_texts()) != 6 or not legend.get_visible():
            return output
        box = legend.get_window_extent(renderer)
        covered, peaks = [], []
        for line in legend.axes.get_lines():
            xy = line.get_xydata()
            if xy.shape != (25, 2) or not np.isfinite(xy[:, 1]).any():
                continue
            peak = xy[np.nanargmax(xy[:, 1])]
            x, y = line.get_transform().transform(peak)
            peaks.append(peak.tolist())
            if box.contains(x, y):
                covered.append(line.get_label())
        if len(peaks) == 6:
            observed.append(dict(time=time.time(), labels=[x.get_text() for x in legend.get_texts()],
                                 peaks=peaks, covered=covered, bounds=list(box.bounds)))
        return output

    with patch.object(Legend, "draw", check):
        yield


def inspect_inputs(agent, kernel, rows):
    ws = agent.workspace
    selections = kernel.services.lookup("builtin.crop_selection.service")
    records = []
    for item in rows:
        page = item["page"]
        snap = agent.data.capture_view_data(page_id=page, scope="source_raw", include_source_transforms=False)
        records.append(dict(page=page, generation=snap.data_generation, revision=agent.page_revision(page),
                            source=snap.source_id, raw_sha256=hashlib.sha256(snap.array.tobytes()).hexdigest(),
                            selections=selections.get_selection_snapshot(page_id=page),
                            params=ws.get_page(page).provenance.get("params", {})))
    return records


def run(args):
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.builtin.agent.dialog import AgentDialog
    from bandscope.kernel.lifecycle import KernelRuntime

    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    app = QApplication.instance() or QApplication([])
    from .live import live_effort, valid_live_events
    profile = _provider()
    report = dict(case=args.case, branch=args.branch, reverse=args.reverse, seed=args.seed,
                  model=profile.model, effort=live_effort(), start=time.time(), requests=[], entries=[], ui=[])
    monitor_writes(out, report.setdefault("writes", []))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "runtime/settings").mkdir(parents=True)
        (root / "runtime/settings/builtin.data.json").write_text(
            json.dumps({"derived_root": str(root / "derived")}), encoding="utf8")
        kernel = KernelRuntime(data_root=root / "runtime", load_external_plugins=False)
        try:
            print("Booting isolated host", flush=True)
            boot = kernel.boot()
            assert boot.ok and boot.healthy
            agent = kernel.active_instance("builtin.agent").plugin.runtime
            agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
            agent.config.model_fetcher = lambda *a: []
            agent.config.set_unsaved(profile)
            agent.config.set_effort(live_effort())
            print("Loading synthetic volumes", flush=True)
            rows = setup(app, kernel, root, args.case, args.reverse, args.seed)
            report["initial_inputs"] = inspect_inputs(agent, kernel, rows)
            dialog = AgentDialog(agent)
            dialog.show()
            app.processEvents()
            ctrl = dialog.controller
            session = ctrl.session
            assert not dialog.selected_sources() and not session.entries
            assert session.work_mode == "analysis" and dialog.mode.currentData() == "ask"
            report.update(inputs=rows, session=session.id, mode=session.work_mode, selected=[],
                          active=agent.workspace.active_page().page_id,
                          policy=dialog.mode.currentData())
            ids = [r["source"] for r in rows[:1 if args.case != "03" else 7 if args.branch == "perturb" else 8]]
            report["choice"] = {
                "02": "用我勾选的那份，请继续。",
                "03": "用我勾选的样品，基准取负延迟有效帧中位数，重复时间先取均值，禁止外推和补齐全缺帧。",
                "04": "用勾选的样品，比较三套不同强度的高斯去噪，零点取原来的 0.01 eV，导出中等去噪那版。",
            }[args.case]
            report["prompt"] = PROMPTS[args.case]
            if args.branch in ("control", "control-only"):
                assert args.case == "04"
                report["prompt"] = CONTROL_PROMPT
                report["choice"] = "使用已勾选样品的原图页面控件，把目前标为 −0.01 eV 的那一层原位定为 0 eV。"
                if args.branch == "control-only":
                    report["prompt"] = CONTROL_ONLY_PROMPT
                    report["choice"] += "只用页面上的能量校准控件，不直接运行插件命令。"
            cursor = 0
            save(out, report)
            faulthandler.cancel_dump_traceback_later()
            with http_intervals(report["requests"]), observe_legends(report.setdefault("legends", [])):
                sent = dialog.send_message(report["prompt"])
                assert sent.get("ok"), sent.get("error_code")
                while time.time() - report["start"] < args.timeout:
                    app.processEvents()
                    ctrl.tick()
                    time.sleep(.015)
                    if len(session.entries) > cursor:
                        for e in session.entries[cursor:]:
                            if e.get("kind") not in ("assistant", "user", "tool", "notice"):
                                continue
                            row = {k: e[k] for k in ("kind", "name", "text", "code", "time", "args", "duration") if k in e}
                            if e.get("kind") == "tool":
                                result = e.get("result") or {}
                                row["result"] = {k: v for k, v in result.items() if k not in ("image", "image_bytes", "image_base64")}
                                print(row["name"], result.get("ok"), result.get("error_code"), flush=True)
                            report["entries"].append(row)
                        cursor = len(session.entries)
                        save(out, report)
                    if args.branch == "perturb" and report["selected"]:
                        disturb(dialog, report)
                    if ctrl.state in ("waiting_plan", "waiting_permission", "waiting_question", "idle", "error"):
                        cards = [c for c in ctrl.cards.values() if c.get("status") == "open"]
                        question = ""
                        if ctrl.state == "idle" and session.entries:
                            question = next((e.get("text", "") for e in reversed(session.entries)
                                             if e.get("kind") == "assistant"), "")
                        if cards and cards[-1]["kind"] == "question":
                            question = json.dumps(cards[-1]["questions"], ensure_ascii=False)
                        if not report["selected"] and re.search("勾选|授权|选择.*(数据|样品|来源)|数据源", question):
                            select(dialog, ids)
                            report["selected"] = ids[:]
                            report["ui"].append(dict(time=time.time(), sources=ids[:], requested=question))
                            if ctrl.state == "idle":
                                if dialog.send_message("已勾选，请继续。").get("ok"):
                                    continue
                        elif (args.case == "04" and re.search("勾选|授权|添加.*来源", question)
                              and re.search("新建|派生|新源|新.*来源|校正|zero", question)):
                            original = {r["source"] for r in rows}
                            new = [src.source_id for src in agent.workspace.list_sources() if src.source_id not in original]
                            if len(new) == 1 and new[0] not in dialog.selected_sources():
                                select(dialog, ids + new)
                                report["ui"].append(dict(time=time.time(), sources=ids + new, requested=question))
                                if ctrl.state == "idle" and dialog.send_message("已勾选新建版本，请继续。").get("ok"):
                                    continue
                        if ctrl.state in ("idle", "error") or not cards:
                            break
                        if len(report["ui"]) > 240 or not handle(dialog, cards[-1], report, out / "exports"):
                            break
                        if args.case == "02" and args.branch == "perturb":
                            disturb(dialog, report)
                        save(out, report)
                else:
                    report["timeout"] = True
                    ctrl.stop()
            report.update(end=time.time(), state=ctrl.state, files=list(collect_files(out)),
                          final_focus=agent.workspace.active_page().page_id if agent.workspace.active_page() else None,
                          task={k: (session.task or {}).get(k) for k in ("id", "task_id", "state", "stop_code")}, pages=[
                dict(page=p.page_id, source=p.source_id, title=p.title,
                     params=dict(p.provenance.get("params", {})), kind=p.page_kind, revision=agent.page_revision(p.page_id))
                for p in agent.workspace.list_pages()])
            report["final_inputs"] = inspect_inputs(agent, kernel, rows)
            selections = kernel.services.lookup("builtin.crop_selection.service")
            report["selections"] = [selections.get_selection_snapshot(page_id=p.page_id)
                                    for p in agent.workspace.list_pages()
                                    if p.page_kind in ("builtin:home", "builtin:axis_integral")]
            if args.case == "04":
                report["volumes"] = []
                for page in agent.workspace.list_pages():
                    if page.page_kind != "builtin:home":
                        continue
                    snap = agent.data.capture_view_data(page_id=page.page_id, scope="source_raw")
                    report["volumes"].append(dict(
                        page=page.page_id, source=page.source_id, energy=snap.axes[2].values.tolist(),
                        array=snap.array.tolist(), transformations=snap.metadata.get("applied_source_transforms")))
            dialog.hide()
            dialog.deleteLater()
        finally:
            save(out, report)
            kernel.shutdown()
            app.processEvents()
    print("state", report["state"], "requests", len(report["requests"]), "actions", len(report["ui"]))
    assert valid_live_events(report["requests"]) and all(
        r["model"] == profile.model and r["effort"] == report["effort"] for r in report["requests"])


if __name__ == "__main__":
    faulthandler.dump_traceback_later(90)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", required=True)
    p.add_argument("--case", choices=PROMPTS, required=True)
    p.add_argument("--branch", choices=["normal", "perturb", "skip", "data", "control", "control-only"], default="normal")
    p.add_argument("--reverse", action="store_true")
    p.add_argument("--seed", type=int)
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--output", type=Path, required=True)
    if not all(os.environ.get(k) and Path(os.environ[k]).resolve() == Path(tempfile.gettempdir()).resolve()
               for k in ("TEMP", "TMP", "TMPDIR")):
        p.error("Run under a disposable process temporary directory")
    args = p.parse_args()
    if args.branch in ("control", "control-only") and args.case != "04":
        p.error("The control branch requires a calibration sample")
    run(args)
    from .science_checks import grade
    grade(args.output)
