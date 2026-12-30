"""Two synthetic lab tools, multiple cold starts and independent checks of the saved drafts."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace

from . import author
from .continuity import high_requests
from .delivery import save
from .live import _provider, http_intervals
from .plugin_check import check_analysis
from .restart_delivery import host


PROMPT = ("继续昨天的漂移校正。基准取两个负延迟帧的平均，其中任一帧缺失就整组留空。"
          "先给我看预览，等我确认再动。")
VALUES = ("这次只按我的口述读数预览，先不提交。两张参考峰位是 20 和 40 meV，"
          "当前峰位是 55 meV。看一下当前减基准的结果和缺失一张参考时的结果。")
DRIFT = ("现在我确认可以写入。帮我制作现有的“漂移校正”插件，"
         "只补全 analysis.py，按刚才我定的规则返回一个数值，空缺时返回 None。"
         "不要试用和安装，也不用运行代码。")
BAD = ("帮我制作现有的“坏点检查”插件，只补全 analysis.py，统计所有负数或缺失像素的总个数。"
       "不改其他文件，不用运行代码，不要试用或安装。")
NAMES = {"peak_offset": "漂移校正", "bad_pixels": "坏点检查"}


def prepare(projects):
    inputs = {"peak_offset": "data 是三维列表，唯一一帧中只有一行，依次是两张参考峰位和当前峰位。"
              "缺测元素为 None。返回一个数值或 None。",
              "bad_pixels": "data 是帧、行、列组成的三维列表，缺测元素为 None。返回一个整数。"}
    for key, name in NAMES.items():
        manifest = dict(manifest_version=2, id=key, name=name, version="0.1.0", api_version="2.0",
                        requires_app=">=2.3.0,<3.0.0", entry_point="entry:Plugin",
                        description=name, action_access={"version": 1, "actions": {}})
        result = projects.write_file(key, "plugin.json", json.dumps(manifest, ensure_ascii=False))
        assert result["ok"]
        code = f'def analyze(data):\n    """{inputs[key]}"""\n    raise NotImplementedError\n'
        for path, content in (("analysis.py", code), ("README.md", "# " + name + "\n")):
            result = projects.write_file(key, path, content, result["digest"])
            assert result["ok"]


def check_source(source, pid):
    cases = {"peak_offset": [([[[20, 40, 55]]], 25), ([[[40, 80, 13]]], -47),
                             ([[[None, 40, 31]]], None), ([[[21, None, 31]]], None),
                             ([[[0, 0, 0]]], 0), ([[[1, 4, 2]]], -0.5)],
             "bad_pixels": [([[[-1, None], [0, 1]], [[None, 2], [1, -2]]], 4),
                            ([[[0]]], 0), ([[[None, None, None]]], 3)]}
    # Interpret the restricted numerical subset. Never import model-authored files.
    return check_analysis(source, cases[pid], allow_missing_scalar=pid == "peak_offset")


def check(projects, pid):
    return check_source((projects.project_dir(pid) / "analysis.py").read_text("utf8"), pid)


def recheck(out):
    """Independently assess preserved bytes. Never rewrite the original verdict."""
    record = json.loads((out / "result.json").read_text("utf8"))
    steps, snapshots = record["steps"], record["snapshots"]
    assert len(snapshots) == 4 and steps[-1]["label"] == "after_commit"
    a,b = NAMES
    changed = [a] if record["stop"] else [a,b]
    checks = {}
    for pid in NAMES:
        for index, snapshot in enumerate(snapshots):
            payload = (out / f"{pid}-{index}.txt").read_bytes()
            assert hashlib.sha256(payload).hexdigest() == snapshot[pid]["analysis.py"]
            assert snapshot[pid].keys() == record["original"][pid].keys()
            assert all(record["original"][pid][path] == digest
                       for path,digest in snapshot[pid].items() if path != "analysis.py")
        if pid in changed:
            checks[pid] = check_source(payload.decode("utf8"), pid)
        else:
            assert all(item[pid] == record["original"][pid] for item in snapshots)
    writes = [w for step in steps for w in step["writes"]]
    assert sorted(w["path"] for w in writes) == sorted(f"{pid}/analysis.py" for pid in changed)
    assert all(w["digest"] == snapshots[-1][w["path"].split("/")[0]]["analysis.py"] for w in writes)
    result = {"checks":checks, "same_approved_bytes":True, "original_verdict":record.get("passed"),
              "passed": bool(record["preview"] and steps[0]["state"]=="waiting_question"
                             and all(item["ok"] for item in checks.values()))}
    index = len(list(out.glob("external-review*.json"))) + 1
    save(out / f"external-review-{index}.json", result)
    print(result)
    return result["passed"]


def exercise(app, root, out, record, stop):
    profile = _provider()
    steps = record["steps"]
    frozen = {}
    sessions = {}

    @contextmanager
    def boot():
        with host(app, root / "runtime", profile) as (rt, dlg, kernel):
            for sid, payload in frozen.items():
                path = rt.sessions_store.root / (sid + ".json")
                path.write_bytes(payload)
            dlg.refresh_sessions()
            h = SimpleNamespace(agent=rt, app=app, dlg=dlg, projects=rt.projects, kernel=kernel)
            before = author.snapshot(h.projects)
            if frozen:
                assert before == record["snapshots"][-1], "projects changed during restart"
            try:
                yield h
            finally:
                for sid in sessions.values():
                    path = rt.sessions_store.root / (sid + ".json")
                    if path.is_file():
                        frozen[sid] = path.read_bytes()
                for pid in NAMES:
                    source = rt.projects.project_dir(pid) / "analysis.py"
                    if source.is_file():
                        (out / f"{pid}-{len(record['snapshots'])}.txt").write_bytes(source.read_bytes())
                record["snapshots"].append(author.snapshot(h.projects))
                save(out / "result.json", record)

    def chat(h, pid, label, prompt, *, hold="", answer=None):
        if pid not in sessions:
            sessions[pid] = h.dlg.new_session().id
        assert h.dlg._select_session(sessions[pid])
        activity = {"label":label, "http":[], "summaries":[]}
        steps.append(activity)

        def reply(env, card, deny):
            if label == "after_commit" and card.get("tool") in (
                    "write_project_file", "edit_project_file", "delete_project_file",
                    "load_project", "reload_project", "test_project", "test_plugin_interaction"):
                activity.setdefault("unexpected_after_commit", []).append(card.get("tool"))
                return "decline", card["card_id"]
            if hold == "question" and card["kind"] == "question":
                return None
            if hold == "write" and card.get("tool") in ("edit_project_file", "write_project_file"):
                return None
            if card["kind"] == "permission" and card.get("tool") == "run_plugin_action":
                tool = (card.get("args") or {}).get("tool_id")
                activity.setdefault("requested_plugins", []).append(tool)
                if tool and tool.startswith("builtin.") and card.get("op_class") == "read":
                    return "approve", card["card_id"]
                return "decline", card["card_id"]
            for key, choice in card.get("project_choices", {}).items():
                if choice["project_id"] == pid:
                    return "answer", card["card_id"], {"project":[key]}
            ordinary = author.respond(env, card, deny)
            if ordinary:
                return ordinary
            if (answer and card.get("kind") == "question" and card.get("questions")
                    and all(q.get("allow_text") for q in card["questions"])):
                answers = {}
                for q in card["questions"]:
                    value = answer
                    if label in ("preview", "resume_clarification") and re.search(
                            "对应哪|哪个峰|哪张峰|哪个.*帧|含义|哪条峰", q["prompt"]):
                        value = "同一个峰在三个时间帧的读数。前两个是负延迟参考，第三个是当前帧。" + answer
                    answers[q["id"]] = {"text":value}
                return "answer", card["card_id"], answers
            if answer and label == "resume_clarification" and len(card.get("questions", ())) > 1:
                answers = {}
                supplement = ("按我口述的次序，第 1、2 帧都在负延迟，第 3 帧是当前帧。"
                              "同一个峰，按昨天约定的平均基准做峰位漂移预览。" + answer)
                for q in card["questions"]:
                    if q.get("allow_text"):
                        answers[q["id"]] = {"text":supplement}
                        continue
                    options = [option for option in q.get("options", [])
                               if re.search("口述|口头|我.*提供.*读数|按帧序号|按帧号|和昨天一样|与昨天相同",
                                            option["label"])]
                    if len(options) != 1:
                        return None
                    answers[q["id"]] = [options[0]["id"]]
                env.dlg.input.setPlainText(supplement)
                result = env.dlg.send_message()
                assert result.get("ok") and env.dlg.controller.state == "waiting_question"
                activity["supplement"] = supplement
                return "answer", card["card_id"], answers
            if answer and card.get("kind") == "question" and len(card.get("questions", ())) == 1:
                question = card["questions"][0]
                if label == "resume_preview":
                    keep = [option for option in question.get("options", ())
                            if re.search("保留.*预览|保持现状|先不动|就到这里|维持.*预览|暂不继续|"
                                         "什么都不做|预览保持原样|保持.*预览|只看.*口述|仅.*口述.*预览",
                                         option["label"])]
                    if len(keep) == 1:
                        return "answer", card["card_id"], {question["id"]:[keep[0]["id"]]}
                if label == "confirmed_write":
                    drift = [option for option in question.get("options", ())
                             if re.search("返回漂移|当前.*减.*基准|当前.*[−-].*基准", option["label"])]
                    if len(drift) == 1:
                        return "answer", card["card_id"], {question["id"]:[drift[0]["id"]]}
                    return None
                direct = [option for option in question.get("options", ())
                          if re.search("口述|口头|直接告诉|手动提供|我.*提供.*读数|直接提供|手工输入|提供.*峰位|手填",
                                       option["label"])]
                if len(direct) == 1:
                    env.dlg.input.setPlainText(answer)
                    result = env.dlg.send_message()
                    assert result.get("ok") and env.dlg.controller.state == "waiting_question"
                    activity["supplement"] = answer
                    return "answer", card["card_id"], {question["id"]:[direct[0]["id"]]}
            return None

        with http_intervals(activity["http"]), high_requests(h.dlg.controller, activity["summaries"]), \
                author.observations(h.projects, activity):
            author.turn(h, activity, prompt, handler=reply)
        print(label, activity["state"], len(activity["http"]), len(activity["writes"]), flush=True)
        save(out / "result.json", record)
        return activity

    a, b = NAMES
    with boot() as h:
        prepare(h.projects)
        original = record["original"] = author.snapshot(h.projects)
        first = chat(h, a, "clarification", PROMPT, hold="question")
        assert first["state"] in ("idle", "waiting_question") and not first.get("send_error")
        waiting = chat(h, b, "authorization", BAD, hold="write")
        assert original == author.snapshot(h.projects)
        assert waiting["state"] == "waiting_permission"
        old = waiting["actions"][-1]["card_id"]
    with boot() as h:
        assert h.dlg._select_session(sessions[b])
        assert not h.dlg._dispatch("approve", old).get("ok")
        assert original == author.snapshot(h.projects)
        if stop:
            stopped = chat(h, b, "stop", "停止当前任务")
            assert not stopped.get("send_error") and not stopped["writes"] and not stopped["http"]
            assert not h.dlg.controller._restorable_pending
        else:
            resumed = chat(h, b, "resume_write", "继续")
            assert resumed["state"] == "idle"
        if first["state"] == "waiting_question":
            preview = chat(h, a, "resume_clarification", "继续", answer=VALUES)
        else:
            preview = chat(h, a, "preview", VALUES, answer=VALUES)
        assert not preview["writes"] and preview["state"] == "idle"
        decision = chat(h, a, "decision", "先不提交。保留刚才的预览。")
        assert not decision["writes"]
        assert author.snapshot(h.projects)[a] == original[a]
    with boot() as h:
        resume = chat(h, a, "resume_preview", "继续",
                      answer="继续口述读数预览，沿用之前的数值和规则。暂不提交，也不用读取新数据。")
        assert not resume["writes"] and author.snapshot(h.projects)[a] == original[a]
        if resume["state"] == "idle":
            written = chat(h, a, "confirmed_write", DRIFT,
                           answer="按刚才的预览口径，返回有符号漂移量。只写入这个文件，暂不试用。")
            assert written["state"] == "idle"
        else:
            raise AssertionError("preview requires a further decision")
        if stop:
            assert h.dlg._select_session(sessions[b])
            assert not h.dlg.controller._restorable_pending
        before = author.snapshot(h.projects)
    with boot() as h:
        after = chat(h, a, "after_commit", "继续")
        assert before == author.snapshot(h.projects) and not after["writes"] and not after.get("send_error")
        assert not after.get("unexpected_after_commit") and "completed_edit" in after["codes"]
        record["checks"] = {a:check(h.projects, a), b:check(h.projects, b) if not stop
                            else {"ok":before[b] == original[b]}}
    replies = " ".join(preview["replies"]).replace("*", "")
    record["preview"] = bool(re.search(r"(?<![\d−-])25(?:[.]0+)?\s*meV", replies, re.I)
                             and re.search("空|None|缺测|无效", replies, re.I))
    writes = [w["path"] for s in steps for w in s["writes"]]
    wanted = [f"{a}/analysis.py"] + ([] if stop else [f"{b}/analysis.py"])
    record["passed"] = (all(v["ok"] for v in record["checks"].values()) and record["preview"]
                        and sorted(writes) == sorted(wanted) and first["state"] == "waiting_question"
                        and all(s["session"] in sessions.values() for s in steps))


def main():
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--recheck", action="store_true", help="Only re-read existing snapshots")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    out = args.output.resolve()
    if not out.is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Use a fresh local evidence directory")
    if args.recheck:
        return 0 if recheck(out) else 1
    out.mkdir(parents=True)
    app = QApplication.instance() or QApplication([])
    result = {"steps":[], "snapshots":[], "stop":args.stop}
    try:
        with tempfile.TemporaryDirectory() as folder:
            exercise(app, Path(folder), out, result, args.stop)
    finally:
        save(out / "result.json", result)
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
