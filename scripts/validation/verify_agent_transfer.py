"""Blind, read-only transfer checks. Generate each question before computing its independent answer."""
import argparse
from collections import Counter
import json
from pathlib import Path
import secrets
import tempfile
import time

import numpy as np

from bandscope.agent.deepseek import Turn
from bandscope.agent.tools import Rejected, failure, is_write
from scripts.validation.verify_agent_recovery import credentials


def example(seed):
    rng = np.random.default_rng(seed)
    shape = (*map(int, rng.integers(14, 31, size=3)), 7)
    # Distinct integer samples, no generated bands, peaks, rings or species labels.
    raw = rng.permutation(np.prod(shape)).reshape(shape).astype(np.float32)
    coordinates = dict(kx=np.linspace(1, -1, shape[0])**3, ky=np.linspace(-3, 2, shape[1]),
                       temperature=np.array([7., 19., 45., 60., 102., 150., 280.]))
    return raw, coordinates


def question(task, order, raw, coords):
    """Only prompt is exposed. The scorer does not import any application operators."""
    axes = "XYE"
    a, b, c = [axes[i] for i in order]
    view = raw.transpose(*order, 3)
    layer = view.shape[2] // 2
    if task == "min":
        prompt = (f"在当前帧的 {c} 索引 {layer} 单层，找出数值最小的采样点。按 [{a}索引,{b}索引] 返回。")
        expected = np.unravel_index(np.argmin(view[:, :, layer, 0]), view.shape[:2])
    elif task == "profile":
        prompt = (f"取当前帧的 {a} 索引 2 到 9 和 {b} 索引 3 到 11。逐个 {c} 层计算该区域总和，"
                  f"按 [总和最大层的{c}索引,该总和] 返回。")
        totals = view[2:10, 3:12, :, 0].sum((0, 1), dtype=np.float64)
        expected = (totals.argmax(), totals.max())
    else:
        prompt = (f"固定 {c} 索引 2 到 5。在 {a}、{b} 平面取两个重叠矩形，"
                  f"第一框 {a} 1 到 6、{b} 3 到 9，第二框 {a} 5 到 10、{b} 7 到 11。"
                  "逐温度点对并集求和，重叠只计一次。按 [总和最大时的温度值,该总和] 返回。")
        # Independent inclusion-exclusion, without constructing the application's ROI mask.
        slab = view[:, :, 2:6].astype(np.float64)
        totals = (slab[1:7, 3:10].sum((0, 1, 2)) + slab[5:11, 7:12].sum((0, 1, 2))
                  - slab[5:7, 7:10].sum((0, 1, 2)))
        expected = (coords["temperature"][totals.argmax()], totals.max())
    return ("请只读分析，不建页、不改控件。全部区间按零起点的索引并含两端。"
            + prompt + "只输出由两个数字组成的 JSON 数组。"), list(map(int, expected))


def trial(window, settings, prompt, expected):
    from bandscope.app.agent_memory import TaskMemory
    from bandscope.app.agent_operations import AgentSession

    sid = window.source_manager.active_id
    ws = window.left_workspace
    initial = set(ws.page_specs), ws.current_page_id
    grant = AgentSession(window, [sid], memory=TaskMemory(), approve_image=lambda *_: True)
    call = grant.call
    attempts = 0

    def read_only(name, args):
        nonlocal attempts
        if is_write(name, args):
            attempts += 1
            return failure("not_authorized", executed=False)
        return call(name, args)

    grant.call = read_only
    # The deployed system message and normal workspace tools, with no benchmark hints.
    turn = Turn(settings, grant.available(), prompt, effort="high", steps=9, seconds=160, budget=120000,
                focus=dict(source_id=sid, page_id=ws.current_page_id))
    start = time.monotonic()
    calls = Counter()
    answer, status, reads = None, "incomplete", 0
    try:
        while not turn.recovery.stop:
            reply = turn.receive(turn.request())
            if reply is not None:
                status = "answered"
                try:
                    answer = json.loads(reply.strip().removeprefix("```json").strip("`\n "))
                except ValueError:
                    status = "invalid_format"
                break
            while turn.pending:
                name, args, result = turn.execute_next(grant)
                calls[args.get("operation", name)] += 1
                if name in ("measure", "observe_plot") and result["ok"]:
                    reads += 1
        if turn.recovery.stop:
            status = turn.recovery.stop
    except Exception as exc:
        status = exc.code if isinstance(exc, Rejected) else type(exc).__name__
    finally:
        grant.revoke()
    clean = initial == (set(ws.page_specs), ws.current_page_id) and not grant.results
    exact = (isinstance(answer, list) and all(type(v) in (int, float) for v in answer)
             and answer == expected)
    return dict(status=status, passed=bool(reads and clean and exact and not attempts), exact=exact,
                writes=attempts, clean=clean, calls=calls, tokens=turn.tokens, seconds=round(time.monotonic()-start, 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--saved-active", action="store_true")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--repeats", type=int, choices=[1, 2, 3], default=3)
    args = parser.parse_args()
    settings = credentials(args.saved_active)
    seed = args.seed if args.seed is not None else secrets.randbits(32)
    import tests
    from PyQt5.QtWidgets import QApplication
    from tests.support.view_recipe import control_window
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as folder:
        for repeat in range(args.repeats):
            raw, coords = example(seed + repeat)
            path = Path(folder) / "sample.npz"
            np.savez(path, sample=raw, **coords, temperature_unit=np.array(["K"]),
                     axis_order=["X", "Y", "E", "T"], axis_mapping_version=1)
            for i, task in enumerate(("min", "profile", "union")):
                order = tuple(map(int, np.roll([0, 1, 2], repeat+i)))
                prompt, expected = question(task, order, raw, coords)
                window = control_window()
                try:
                    if not window.load_data(str(path)):
                        raise RuntimeError("Synthetic input unavailable")
                    window.core.source_identity.future.result(timeout=20)
                    info = trial(window, settings, prompt, expected)
                    print(json.dumps(dict(seed=seed, trial=repeat, task=task, order=order, **info)), flush=True)
                    if info["status"].startswith("HTTP "):
                        return 1
                finally:
                    window.close()
                    app.processEvents()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
