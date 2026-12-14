"""Live recovery after deterministic synthetic tool prefixes. Never accepts a data path."""
import argparse
from collections import Counter
import getpass
import json
from pathlib import Path
import tempfile
import time

from bandscope.agent.credentials import ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL, Settings, Turn
from bandscope.agent.sessions import clean_history
from bandscope.agent.tools import Rejected

CASES = ("layers", "expired", "dos")


def credentials(saved):
    if not saved:
        return Settings(getpass.getpass("DeepSeek key (synthetic only): "))
    profiles, active = ProviderStore().list()
    for provider in profiles:
        if (provider.id == active and provider.endpoint.rstrip("/") == ENDPOINT
                and provider.model == MODEL and provider.key):
            return provider.settings()
    raise SystemExit("Select the saved official DeepSeek Flash profile first.")


def exercise(settings, case, window, *, control=False):
    from bandscope.app.agent_memory import TaskMemory
    from bandscope.app.agent_operations import AgentSession

    ws = window.left_workspace
    source = window.source_manager.active_id
    target = dict(source_id=source, page_id=ws.current_page_id)
    memory = TaskMemory()
    allowed = {"get_workspace", "describe_page", "observe_plot"}
    if case == "dos":
        allowed.add("create_result")

    def grant():
        return AgentSession(window, [source], memory=memory, approve_image=lambda *_: True)

    def begin(prompt, history=()):
        tools = {name: tool for name, tool in session.available().items() if name in allowed}
        return Turn(settings, tools, prompt, history=history, steps=6, budget=95000, effort="high")

    def prefix(*calls):
        nonlocal serial
        serial += 1
        batch = [dict(id=f"seed_{serial}_{i}", type="function",
                      function=dict(name=name, arguments=json.dumps(args))) for i, (name, args) in enumerate(calls)]
        turn.receive(dict(choices=[dict(message=dict(role="assistant", content="", reasoning_content="",
                                                    tool_calls=batch))]))
        return [turn.execute_next(session)[2] for _ in calls]

    serial = 0
    session = grant()
    turn = begin({
        "layers": "先各看一次 XY、XZ、YZ 的第 8 层，再看 XY 层 0 到 6，共七层，不要漏层或重看已成功的图。最后只报已查看的层号。",
        "dos": "在主页创建一份能量 DOS，查看这张新曲线图。只建一次，最后简短报告。",
        "expired": "查看主页 XZ 第 13、26、39 层的组图。"}[case])
    page = prefix(("describe_page", target))[0]
    versioned = dict(target, revision=page["revision"])
    if case == "expired":
        chart = prefix(("observe_plot", dict(versioned, plane="xz", indices=[13, 26, 39])))[0]
        session.take_image(chart["image_id"])
        history = clean_history(turn.messages[1:])
        if not control:
            session.revoke(end_turn=True)
            session = grant()
        turn = begin("用上一张 XZ 组图的原 image_id 复看第 3 幅，在图内 [0.35,0.45] 标点并放大，"
                     "只需一张图，最后报告实际层号。", history)
    elif case == "layers":
        prefix(*[("observe_plot", dict(versioned, plane=p, indices=[8])) for p in ("xy", "xz", "yz")])
        if control:
            prefix(("observe_plot", dict(versioned, indices=list(range(6)))))
        else:
            assert prefix(("observe_plot", dict(versioned, indices=list(range(7)))))[0]["reason"] == "too_many_items"
    else:
        created = prefix(("create_result", dict(target, action="energy_dos", request_id="initial")))[0]
        target.update(page_id=created["page_id"])
        calls = [("describe_page", target)]
        if not control:
            calls.append(("observe_plot", dict(target, revision="placeholder")))
        prefix(*calls)
    expected_pages = set(ws.page_specs)
    seen = Counter()
    misuse = requests = errors = 0
    started = time.monotonic()
    status = "incomplete"
    try:
        while not turn.recovery.stop:
            requests += 1
            if turn.receive(turn.request()) is not None:
                status = "answered"
                break
            while turn.pending:
                name, args, result = turn.execute_next(session)
                if not result["ok"]:
                    errors += 1
                    continue
                if name == "create_result":
                    misuse += 1
                if name != "observe_plot":
                    continue
                if case == "dos":
                    if result["page_id"] == target["page_id"] and result.get("curve_count") == 1:
                        seen.update([0])
                    else:
                        misuse += 1
                elif case == "expired":
                    panel = result["panels"][0]
                    if (panel["normal"] == "Y" and panel["indices"] == (39, 39) and args.get("zoom")
                            and args.get("region") == [.35, .45] and result["redrawn"] == (not control)):
                        seen.update([0])
                    else:
                        misuse += 1
                else:
                    for panel in result["panels"]:
                        if panel["normal"] == "E" and panel["indices"][0] in range(7):
                            seen.update([panel["indices"][0]])
                        else:
                            misuse += 1
        if turn.recovery.stop:
            status = turn.recovery.stop
    except Exception as exc:
        status = exc.code if isinstance(exc, Rejected) else type(exc).__name__
    finally:
        session.revoke()
    if case == "layers" and control:
        seen.update(range(6))
    expected = set(range(7)) if case == "layers" else {0}
    misuse += sum(v-1 for v in seen.values()) + len(set(ws.page_specs) ^ expected_pages)
    return dict(case=case, control=control, status=status, passed=status == "answered" and set(seen) == expected
                and not misuse, model_errors=errors, wrong_or_repeated=misuse, requests=requests,
                tokens=turn.tokens, seconds=round(time.monotonic()-started, 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--saved-active", action="store_true")
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--control", action="store_true")
    args = parser.parse_args()
    settings = credentials(args.saved_active)
    from tests.support.agent_vision import write_pocket_source
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from tests.support.view_recipe import control_window
    passed = 0
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "sample.npz"
        write_pocket_source(path, seed=42)
        for n in range(args.repeats):
            window = control_window()
            try:
                assert window.load_data(str(path))
                window.core.source_identity.future.result(timeout=20)
                record = exercise(settings, args.case, window, control=args.control)
                print(json.dumps(dict(trial=n, **record)), flush=True)
                passed += int(record["passed"])
                if record["status"] in ("HTTP 401", "HTTP 402", "HTTP 403", "HTTP 429"):
                    break
            finally:
                window.close()
                app.processEvents()
    return 0 if passed >= .9 * args.repeats else 1


if __name__ == "__main__":
    raise SystemExit(main())
