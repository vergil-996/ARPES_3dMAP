"""Blind, synthetic image-only localization through the real BandScope tool transport."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import getpass
import json
from pathlib import Path
import random
import tempfile

import tests
from tests.support.agent_vision import plot_context, pocket_pair, write_pocket_source

from bandscope.agent.deepseek import Settings, Turn
from bandscope.agent.tools import TOOLS, Rejected
from bandscope.rendering.agent_plot import render_plot


PAGE = {"axes": {"X": {"label": "kx"}, "Y": {"label": "ky"}, "E": {"label": "E (index)"}}}
TARGET = dict(source_id="sample", page_id="home", revision="fixed")
PROMPT = (
    "请只看这次工具返回的图，在绘图区内找到唯一的空心亮环，不要选实心亮斑。"
    "沿 0.1 间距的虚线对齐：u 只读上边蓝色刻度向右增大，v 只读右边蓝色刻度向下增大。"
    "不要读左、下的物理坐标。只返回环心的一个归一化坐标 JSON 数组 [u,v]，不加解释。"
    "没有图片时返回 []，禁止猜测。"
)


class SyntheticPlot:
    def __init__(self, png):
        self.png = png

    def call(self, name, args):
        if name != "observe_plot" or args != dict(TARGET, indices=[0]):
            raise ValueError("unexpected probe")
        return dict(ok=True, image_id="map") if self.png else dict(ok=False, error_code="image_declined")

    def take_image(self, image_id):
        if image_id != "map":
            raise ValueError("unexpected image")
        return self.png


def locate(settings, png, effort):
    turn = Turn(settings, {"observe_plot": TOOLS["observe_plot"]}, PROMPT, effort=effort, steps=1)
    call = dict(id="plot_1", type="function", function=dict(
        name="observe_plot", arguments=json.dumps(dict(TARGET, indices=[0]))))
    turn.receive({"choices": [{"message": {"role": "assistant", "content": "",
                                          "reasoning_content": "", "tool_calls": [call]}}]})
    turn.execute_next(SyntheticPlot(png))
    turn.tools.clear()
    try:
        answer = turn.receive(turn.request())
    except Rejected as exc:
        if exc.code not in ("incomplete_response", "empty_reply", "unexpected_tools"):
            raise
        return None, turn.tokens
    try:
        region = json.loads(answer.strip().removeprefix("```json").strip("`\n "))
        if isinstance(region, list) and len(region) == 1 and isinstance(region[0], list):
            region = region[0]
        if region == []:
            return [], turn.tokens
        TOOLS["observe_plot"].validate(dict(TARGET, image_id="map", region=region))
        return region if len(region) == 2 else None, turn.tokens
    except (Rejected, TypeError, ValueError):
        return None, turn.tokens


def evaluate(settings, pairs=1, repeats=1, effort="high", first_seed=0):
    if not settings.supports_plot() or not 1 <= pairs <= 10 or not 1 <= repeats <= 3:
        raise ValueError("Use Flash, 1-10 pairs, 1-3 rounds.")
    cases = []
    for seed in range(first_seed, first_seed + pairs):
        for image, truth in pocket_pair(seed):
            context = plot_context(image)
            png, panels, _ = render_plot(context, PAGE, {"indices": [0]})
            for repeat in range(repeats):
                cases.append(((seed, repeat), png, panels[0], context["coords"], truth))
    random.Random(42).shuffle(cases)
    hits = {}
    control, tokens = locate(settings, None, effort)
    invalid = 0
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = workers.map(lambda case: locate(settings, case[1], effort), cases)
        for (identity, _, panel, coords, truth), (region, usage) in zip(cases, results):
            tokens += usage
            invalid += not region
            hit = False
            if region:
                center = tuple(bounds[0] for bounds in panel.locate(coords, region))
                hit = bool(truth[center])
            hits.setdefault(identity, []).append(hit)
    passed = sum(all(group) for group in hits.values())
    report = {"effort": effort, "first_seed": first_seed, "blind_pairs": len(hits),
              "both_correct": passed, "no_point": invalid,
              "images_correct": sum(sum(group) for group in hits.values()),
              "without_image_abstained": control == [], "tokens": tokens}
    print(json.dumps(report), flush=True)
    return passed >= .9 * len(hits) and control == []


def exercise(settings):
    """Let the model request the image, check a misplaced marker, and point again."""
    from PyQt5.QtWidgets import QApplication
    from bandscope.app.agent_operations import AgentSession
    from tests.support.view_recipe import control_window

    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as folder:
        window = control_window()
        try:
            path = Path(folder) / "sample.npz"
            truth = write_pocket_source(path, seed=42)
            if not window.load_data(str(path)):
                raise RuntimeError("Synthetic input unavailable")
            window.core.source_identity.future.result(timeout=20)
            session = AgentSession(window, [window.source_manager.active_id],
                                   approve_image=lambda png, page: True)
            tools = {name: TOOLS[name] for name in ("get_workspace", "describe_page", "observe_plot")}
            prompt = (
                "请查看主页 E 索引 4 的 XY 单层图。我猜空心亮环中心在绘图区 [0.5,0.5]。"
                "先取图，再用 image_id 和这个点调用 observe_plot 标记核实。若偏了，"
                "请重新调用 observe_plot 传入你读出的环心单点，不放大，复看青色十字是否已在环内。"
                "读上方 u、右侧 v 蓝色刻度，不要把实心亮斑误当空心环。最后简短报告。"
            )
            turn = Turn(settings, tools, prompt, steps=10)
            points = []
            observations = 0
            while turn.receive(turn.request()) is None:
                while turn.pending:
                    name, args, result = turn.execute_next(session)
                    if name != "observe_plot" or not result["ok"]:
                        continue
                    observations += 1
                    if len(args.get("region", [])) == 2 and result["panels"][0]["indices"] == (4, 4):
                        center = tuple(bounds[0] for bounds in result["region"]["indices"])
                        points.append(bool(truth[center]))
            print(json.dumps(dict(images=observations, inside_ring=points, tokens=turn.tokens)))
            return len(points) >= 2 and not points[0] and points[-1]
        finally:
            window.close()
            app.processEvents()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--interaction", action="store_true")
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--first-seed", type=int, default=0)
    parser.add_argument("--effort", choices=("off", "high", "max"), default="high")
    args = parser.parse_args()
    settings = Settings(getpass.getpass("DeepSeek key (synthetic images only): "))
    if args.interaction:
        passed = exercise(settings)
    else:
        passed = evaluate(settings, args.pairs, args.repeats, args.effort, args.first_seed)
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
