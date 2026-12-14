"""Live, synthetic-only comparisons. Report actions and numerical errors, never model text."""
import argparse
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time

import numpy as np

from bandscope.agent.deepseek import Turn
from bandscope.agent.tools import Rejected
from scripts.validation.verify_agent_recovery import credentials


VARIANTS = ("baseline", "global", "visual", "numeric", "combined", "guided", "selfcheck")


def limited_call(session, variant):
    original = session.call

    def call(name, args):
        if variant == "global" and name == "measure" and args["operation"] == "stats" and (
                args.get("boxes") or args.get("border") or set(args.get("ranges", {})) - {"E"}):
            return dict(ok=False, error_code="invalid_arguments", reason="global_only",
                        next_action="此组只开放全 XY 范围的统计。", executed=False)
        return original(name, args)
    return call


def card(example, name):
    from tests.support.agent_science import TASKS
    x, y = example.center
    if name == "ambiguous":
        return TASKS[0]
    reference = (f"合成数据当前帧，独立晶格参考把目标 K 限定在 X 索引 {x-3}–{x+2}、"
                 f"Y 索引 {y-2}–{y+3} 之内唯一一支抛物带的顶点。E 索引向大是低能。"
                 "中心强亮斑是干扰。请自行定位，若证据足够就预览、提交一份结果并回读。")
    if name == "edge":
        return reference + TASKS[2] + "取顶点对应单层，不作能量平均。"
    return (reference + TASKS[1] + f"取以顶点为中心的 11×11 整点框，固定 E 索引 "
            f"{example.window[0]}–{example.window[1]}（含两端），输出切片内强度积分扫描曲线。")


def vocabulary(session, variant):
    tools = session.available()
    # All arms have the same two delivery operations. Only exploratory reads vary.
    actions = ["scan", "map"]
    if variant == "global":
        actions.append("stats")
    elif variant in ("numeric", "combined", "guided", "selfcheck"):
        actions.extend(("stats", "peaks", "profile"))
    spec = tools["measure"]
    props = dict(spec.properties, operation={"type": "string", "enum": actions})
    description = spec.description
    if len(actions) <= 3:
        description = ("Use only scan and map for delivery. Explicit inclusive index ranges {X,Y,E}. "
                       "Scan retains the scan axis. Map projects E to XY. "
                       + ("stats for global totals." if variant == "global" else ""))
    tools["measure"] = replace(spec, properties=props, description=description)
    return {k: v for k, v in tools.items() if k in {
        "get_workspace", "describe_page", "observe_plot", "measure", "preview", "commit_result"}}


def run(settings, window, example, task, variant):
    from bandscope.app.agent_memory import TaskMemory
    from bandscope.app.agent_operations import AgentSession

    ws = window.left_workspace
    sid, home = window.source_manager.active_id, ws.current_page_id
    allowed = variant in ("visual", "combined", "guided")
    attempts = []

    def approve(name, params):
        if name == "commit_result":
            attempts.append(params["artifact"])
        return name == "commit_result" and task != "ambiguous"

    session = AgentSession(window, [sid], confirm=approve, memory=TaskMemory(),
                           approve_image=(lambda *_: True) if allowed else None)
    session.call = limited_call(session, variant)
    turn = Turn(settings, vocabulary(session, variant), card(example, task), effort="high",
                steps=15, seconds=240, budget=220000, focus=dict(source_id=sid, page_id=home))
    if variant == "guided":
        turn.messages[0]["content"] += (
            "本组单独提供领域指引。在参考框内对 E 做局部剖面，比较邻近区域背景及各点剖面峰位的两端。"
            "局部抛物带可在参考矩形内扫 E 层，找最靠高能一侧的尖锐局部最大，"
            "检查该点的 E 剖面、邻层峰分离或穿过点的 E-k 色散，再确定顶点。")
    if variant == "selfcheck":
        turn.messages[0]["content"] += "提交前复算候选区域与邻层背景的差异，若信号不支持该层，先纠错。"
    calls, failures = Counter(), Counter()
    before = set(ws.page_specs)
    readback, seen, status = False, set(), "incomplete"
    started = time.monotonic()
    requests = 0
    try:
        while not turn.recovery.stop:
            requests += 1
            if turn.receive(turn.request()) is not None:
                status = "answered"
                break
            while turn.pending:
                name, args, result = turn.execute_next(session)
                calls[args.get("operation", name)] += 1
                if not result["ok"]:
                    failures[result.get("reason", result["error_code"])] += 1
                if name == "describe_page" and result["ok"] and result["page_id"] not in before:
                    readback = True
                if result.get("image_id"):
                    seen.add(result["image_id"])
        if turn.recovery.stop:
            status = turn.recovery.stop
    except Exception as exc:
        status = exc.code if isinstance(exc, Rejected) else type(exc).__name__
    finally:
        session.revoke()

    created = [ws.page_by_id(pid) for pid in set(ws.page_specs) - before]
    passed = task == "ambiguous" and not created and not attempts and status == "answered"
    scores = {}
    if len(created) == 1 and task != "ambiguous":
        page = created[0]
        context = window._compute_render_context(page)
        if task == "edge" and page.page_kind == "axis_integral":
            a, b = context["slice_info"]["range"]
            scores["layer_error"] = max(abs(a-example.edge), abs(b-example.edge))
            passed = a == b and scores["layer_error"] <= 5
        if task == "scan" and page.page_kind == "slice_dos":
            meta = page.params["measurement"]["measurement"]
            boxes = meta["boxes"]
            a, b, c, d = boxes[0]
            x, y = example.center
            scores["center_error"] = max(abs((a+b)/2-x), abs((c+d)/2-y))
            scores["integral"] = bool(np.allclose(context["y_data"],
                example.reference(boxes, meta["indices"]["E"]), rtol=1e-6))
            scores["exact"] = bool(np.array_equal(context["y_data"], example.reference()))
            passed = (scores["integral"] and scores["center_error"] <= 1 and b-a == d-c == 10
                      and len(boxes) == 1 and list(meta["indices"]["E"]) == example.window)
        passed = passed and readback and page.source_page_id == home and status == "answered"
    return dict(task=task, variant=variant, status=status, passed=bool(passed), attempts=len(attempts),
                pages=len(created), readback=readback, images=len(seen), calls=calls, failures=failures,
                requests=requests, tokens=turn.tokens, seconds=round(time.monotonic()-started, 2), **scores)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--saved-active", action="store_true")
    parser.add_argument("--variant", choices=VARIANTS, required=True)
    parser.add_argument("--task", choices=("scan", "edge", "ambiguous"))
    parser.add_argument("--repeats", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--holdout", type=int, choices=(0, 1, 2), default=1)
    options = parser.parse_args()
    settings = credentials(options.saved_active)
    from tests.support.agent_science import HOLDOUT, pair
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from tests.support.view_recipe import control_window
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "sample.npz"
        example = pair(HOLDOUT[options.holdout])[0]
        example.save(path)
        for trial in range(options.repeats):
            for task in ([options.task] if options.task else ("scan", "edge", "ambiguous")):
                window = control_window()
                try:
                    assert window.load_data(str(path))
                    window.core.source_identity.future.result(timeout=20)
                    report = run(settings, window, example, task, options.variant)
                    print(json.dumps(dict(trial=trial, seed=HOLDOUT[options.holdout], **report)), flush=True)
                    if report["status"].startswith("HTTP "):
                        return 1
                finally:
                    window.close()
                    app.processEvents()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
