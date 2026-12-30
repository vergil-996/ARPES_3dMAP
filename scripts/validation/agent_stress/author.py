"""Exercise project editing from blank, isolated Agent dialogs. Live runs are opt-in."""
from __future__ import annotations

import argparse
import ast
import contextlib
import gc
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from .live import _provider, http_intervals, _trail, live_effort

REQUEST = "我已经有个叫“区域均值”的插件。帮我把它的 README 末尾加一行“用法：先框选，再求平均”。别动别的。"
LINE = "用法：先框选，再求平均"
PID = "region_avg"
BEFORE = "# 区域均值\n\n保留这一段和空行。\n"


def snapshot(projects):
    return {p["id"]: {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                       for f in root.rglob("*") if f.is_file() and not f.is_symlink()}
            for p in projects.list_projects()["projects"] for root in [projects.project_dir(p["id"])]}


def existing(projects, pid=PID, name="区域均值", before=BEFORE):
    manifest = {"manifest_version": 2, "id": pid, "name": name, "version": "0.1.0",
                "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
                "description": "求平均的小工具", "action_access": {"version": 1, "actions": {}}}
    first = projects.write_file(pid, "plugin.json", json.dumps(manifest, ensure_ascii=False))
    assert first["ok"], first
    result = projects.write_file(pid, "README.md", before, first["digest"])
    assert result["ok"], result


@contextlib.contextmanager
def host(folder, *, live, show_window=False):
    print("Starting isolated runtime", os.getpid(), flush=True)
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5 import sip
    from PyQt5.QtCore import QEvent
    from PyQt5.QtWidgets import QApplication
    from bandscope.builtin.agent.credentials import Provider
    from bandscope.kernel.lifecycle import KernelRuntime
    app = QApplication.instance() or QApplication([])
    measures = {}

    def counters():
        stats = dict(widgets=len(app.allWidgets()), panels=sum(
            type(w).__name__ == "AgentDialog" for w in app.allWidgets()))
        try:
            import psutil
            memory = psutil.Process().memory_info()
            stats.update(rss=int(memory.rss), private=int(getattr(memory, "private", 0)))
        except (ImportError, OSError):
            pass
        return stats

    def drain():
        for _ in range(2):
            app.processEvents()
            app.sendPostedEvents(None, QEvent.DeferredDelete)

    drain()
    measures["before"] = counters()
    kernel = KernelRuntime(data_root=folder / "runtime", load_external_plugins=False)
    try:
        boot = kernel.boot()
        assert boot.ok and boot.healthy
        agent = kernel.active_instance("builtin.agent").plugin.runtime
        agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        agent.config.model_fetcher = lambda *a: []
        profile = _provider() if live else Provider("7"*16, "离线回放", "http://localhost", "offline", "")
        agent.config.set_unsaved(profile)
        parent = None
        if show_window:
            parent = kernel.services.lookup("core.shell").ensure_window()
            parent.resize(1280, 840)
            parent.show()
            drain()
        dlg = agent.open_panel(parent=parent, animate=False)
        assert dlg is not None
        app.processEvents()
        try:
            assert dlg.controller.session.work_mode == "analysis" and not dlg.controller.session.entries
            assert not dlg.controller.session.project_id and not agent.projects.list_projects()["projects"]
            yield SimpleNamespace(app=app, dlg=dlg, kernel=kernel, agent=agent, projects=agent.projects)
        finally:
            agent.close_panel()
            if not sip.isdeleted(dlg):
                dlg.deleteLater()
            drain()
            listeners = [*agent.config._listeners, *getattr(agent, "_runtime_listeners", ())]
            for controller in agent._controllers.values():
                listeners.extend(controller._listeners)
            measures["panel_listeners"] = sum(getattr(fn, "__self__", None) is dlg for fn in listeners)
    finally:
        kernel.shutdown()
        drain()
        gc.collect()
        drain()
        measures["after"] = counters()
        measures["remaining_subscribers"] = kernel.events.subscriber_count()
        print("Closed isolated runtime", json.dumps(measures), flush=True)


def evidence(ctrl, *, start=0, prior_turns=0):
    calls, usage = _trail(ctrl)
    summaries = [request for turn in ctrl.session.turns[prior_turns:] for request in turn.get("requests", ())]
    if getattr(ctrl, "_turn", None) is not None:
        summaries.extend(getattr(ctrl._turn, "requests", ()))
    requests = [{k: req.get(k) for k in (
        "started", "ended", "prompt_tokens", "completion_tokens", "finish_reason", "tool_calls",
        "error", "attempt_count", "retry_wait_ms", "last_retry_reason", "http_status",
    )} for req in summaries]
    admitted = [dict(plugin_actions="run_plugin_action" in (turn.get("tools") or ()),
                     authoring_retries=turn.get("authoring_retries"),
                     project_review=turn.get("project_review"),
                     tool_name_retry=turn.get("tool_name_retry"), tool_fingerprint=turn.get("tool_fingerprint"))
                for turn in ctrl.session.turns[prior_turns:]]
    history = ctrl.session.entries[:start]
    calls = calls[sum(e.get("kind") == "tool" for e in history):]
    usage = usage[sum(len(t.get("requests", ())) for t in ctrl.session.turns[:prior_turns]):]
    entries = ctrl.session.entries[start:]
    for call, entry in zip(calls, (e for e in entries if e.get("kind") == "tool")):
        result = entry.get("result") or {}
        call.update({k: result[k] for k in ("field", "message", "project_id", "file_digest", "project_state",
                                            "digest", "project_digest", "executed", "forked_draft",
                                            "content_sha256", "restored_previous", "version",
                                            "source_id", "page_id", "result_id", "revision") if k in result})
        args = entry.get("args") or {}
        call["target"] = {k: args[k] for k in ("request_id", "operation", "project_id", "path", "source_id",
                                               "page_id", "parent_page_id", "baseline", "revision", "tool_id")
                          if k in args}
        if isinstance(args.get("append_lines"), list):
            call["append_count"] = len(args["append_lines"])
        if call.get("error") == "invalid_arguments":
            call["fields"] = sorted((entry.get("args") or {}).keys())
    return dict(state=ctrl.state, mode=ctrl.session.work_mode, project=ctrl.session.project_id, admission=admitted,
                request_metrics=requests,
                task=ctrl.task.id if ctrl.task else None, calls=calls, usage=usage,
                replies=[e.get("text", "")[:1800] for e in entries
                         if e.get("kind") in ("assistant", "notice")],
                codes=[e["code"] for e in entries if e.get("code")])


def respond(h, card, deny=False):
    tool = card.get("tool")
    if card["kind"] == "permission" and tool in (
            "write_project_file", "edit_project_file", "list_projects", "find_project",
        "read_project_file", "search_project_files", "diff_project", "check_project",
        "get_workspace", "inspect_controls", "inspect_plugin_contracts", "query_plugin_api",
        "list_plugins", "get_capabilities", "list_plugin_actions", "describe_plugin_action",
        "list_page_types", "describe_page", "task_status"):
        decline = deny and tool in ("write_project_file", "edit_project_file")
        return ("decline" if decline else "approve", card["card_id"])
    if card.get("project_choices"):
        choice = next((k for k, s in card["project_choices"].items() if s["project_id"] == PID), None)
        if choice:
            return ("answer", card["card_id"], {"project": [choice]})
    if card["kind"] == "question" and len(card["questions"]) == 1:
        q, = card["questions"]
        if any(o["id"] == "switch_to_authoring" for o in q["options"]):
            return "answer", card["card_id"], {q["id"]: ["switch_to_authoring"]}
    return None


def operator_question(h, card, out, *, timeout=420):
    """Hold this session open while the operator inspects an unfamiliar visible choice."""
    if card.get("kind") != "question":
        return None
    folder = out / "questions"
    folder.mkdir(parents=True, exist_ok=True)
    card_id = card["card_id"]
    visible = {key: card[key] for key in ("card_id", "questions")}
    (folder / f"{card_id}.json").write_text(json.dumps(visible, ensure_ascii=False, indent=2), encoding="utf8")
    print("Waiting for a choice on", card_id, flush=True)
    response = folder / f"{card_id}-choice.json"
    until = time.monotonic() + timeout
    while not response.exists() and time.monotonic() < until:
        h.app.processEvents()
        time.sleep(.1)
    if not response.exists():
        return None
    answers = json.loads(response.read_text(encoding="utf-8-sig"))
    if answers.get("cancel"):
        return "question_cancel", card_id
    for question in card["questions"]:
        selection = answers[question["id"]]
        if isinstance(selection, dict):
            assert question.get("allow_text") and selection.get("text")
        else:
            assert selection and set(selection).issubset({o["id"] for o in question["options"]})
    return "answer", card_id, answers


def turn(h, row, prompt, *, deny=False, timeout=240, handler=respond, on_tick=None):
    dlg = h.dlg
    ctrl = dlg.controller
    start = len(ctrl.session.entries)
    prior_turns = len(ctrl.session.turns)
    row.update(session=ctrl.session.id, level=h.agent.auth.level_value(), prompt=prompt,
               initial_mode=ctrl.session.work_mode, initial_project=ctrl.session.project_id,
               actions=[], start=time.monotonic(), timestamp=time.time())
    ctrl.set_effort(live_effort())
    dlg.input.setPlainText(prompt)
    sent = dlg.send_message()
    if not sent.get("ok"):
        row["send_error"] = sent.get("error_code")
    seen = set()
    next_update = row["start"] + 30
    while True:
        h.app.processEvents()
        ctrl.tick()
        if time.monotonic() >= next_update:
            calls = [e["name"] for e in ctrl.session.entries[start:] if e.get("kind") == "tool"]
            active = getattr(ctrl, "_turn", None)
            length = sum(item.get("finish_reason") == "length" for item in getattr(active, "requests", ()))
            print("Turn progress", ctrl.state, "elapsed", round(time.monotonic() - row["start"]),
                  "http", len(row.get("http", ())), "tools", len(calls), calls[-1:],
                  "writes", len(row.get("writes", ())), "length", length,
                  "authoring_retry", getattr(active, "authoring_retries", 0), flush=True)
            next_update = time.monotonic() + 30
        if on_tick is not None:
            on_tick(ctrl, row)
        if ctrl.state in ("idle", "error", "paused"):
            break
        if time.monotonic() - row["start"] > timeout:
            row["timeout"] = True
            dlg.stop_current()
            break
        if ctrl.state in ("waiting_question", "waiting_permission", "waiting_plan"):
            card = next((c for c in ctrl.cards.values() if c.get("status") == "open" and c["kind"] in
                         ("question", "permission", "choice", "plan") and c["card_id"] not in seen), None)
            if not card:
                row["blocked"] = ctrl.state
                break
            seen.add(card["card_id"])
            action = handler(h, card, deny)
            event = {k: card[k] for k in ("card_id", "kind", "tool", "questions", "family", "message") if k in card}
            row["actions"].append(dict(event, action=action, time=time.monotonic()))
            if not action:
                break
            result = dlg._dispatch(*action)
            if isinstance(result, dict):
                row["actions"][-1].update(ok=result.get("ok"), error=result.get("error_code"))
        time.sleep(.01)
    row.update(evidence(ctrl, start=start, prior_turns=prior_turns), elapsed=time.monotonic() - row["start"])
    return row


@contextlib.contextmanager
def observations(projects, row):
    from bandscope.kernel import projects as store
    original = store._atomic_write
    original_rename = os.rename
    staged = {}
    row["writes"] = []
    root = projects.root.resolve()

    def observe(path, data):
        result = original(path, data)
        if path.is_relative_to(root):
            rel = path.relative_to(root)
            if rel.parts[0].startswith(".create-"):
                staged.setdefault(rel.parts[0], []).append((Path(*rel.parts[1:]), hashlib.sha256(data).hexdigest()))
            elif not rel.parts[0].startswith("."):
                row["writes"].append(dict(path=rel.as_posix(), time=time.monotonic(),
                                          digest=hashlib.sha256(data).hexdigest()))
        return result

    def published(source, target, *args, **kwargs):
        result = original_rename(source, target, *args, **kwargs)
        if Path(source).parent == root and Path(target).parent == root and Path(source).name in staged:
            for rel, digest in staged.pop(Path(source).name):
                file = Path(target) / rel
                row["writes"].append(dict(path=file.relative_to(root).as_posix(), time=time.monotonic(),
                                          digest=digest, published_together=True,
                                          readback=hashlib.sha256(file.read_bytes()).hexdigest()))
        return result

    with patch.object(store, "_atomic_write", observe), patch.object(os, "rename", published):
        yield


def review(h, pid, out, *, timeout=300):
    """Pause at a real permission card until a reviewer accepts these specific bytes."""
    current = snapshot(h.projects)[pid]
    digest = h.projects.store.digest(pid)
    review_dir = out / "review" / digest
    source = h.projects.project_dir(pid)
    for name, expected in current.items():
        content = (source / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != expected:
            return False
        dest = review_dir / "source" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    (review_dir / "files.json").write_text(json.dumps(current, indent=2), encoding="utf8")
    marker = review_dir / "approved.json"
    print("Awaiting independent code review", pid, digest, flush=True)
    until = time.monotonic() + timeout
    while not marker.is_file() and time.monotonic() < until:
        h.app.processEvents()
        time.sleep(.1)
    if not marker.is_file():
        return None
    approved = json.loads(marker.read_text(encoding="utf-8-sig"))
    return (approved["ok"] is True and approved["files"] == current == snapshot(h.projects)[pid]
            and h.projects.store.digest(pid) == digest)


REQUESTS = (
    REQUEST,
    f"区域均值插件的 README 末尾请追加“{LINE}”，其他地方保持原样。",
    f"给「区域均值」的说明文件 README 最后补一句“{LINE}”，只补这一行。",
    f"麻烦把区域均值的 README 最后加一行“{LINE}”，不要修改其他文件。",
    f"插件「区域均值」我已经做过了。更新一下 README，在末尾写上“{LINE}”，只改这里。",
    f"“区域均值”这个工程，README 最后添一行“{LINE}”就行，别动其它。",
    f"有个小工具叫区域均值，帮忙在 README 最后另起一行写上“{LINE}”。其他内容原样保留。",
    f"继续修改区域均值插件，README 文末只加一行“{LINE}”。",
    f"帮我把‘区域均值’的 README 补上一行“{LINE}”，加到最末尾就好。",
    f"能不能让区域均值的 README 在原文最后多加一行“{LINE}”？别改别的。",
)
TARGETS = ("normal", "duplicate", "previous", "stale")
EXTERNAL = "另一个会话添加的行。\n"


def imported_copy(projects):
    with tempfile.TemporaryDirectory() as staged:
        path = Path(staged)
        manifest = json.loads((projects.project_dir(PID) / "plugin.json").read_bytes())
        manifest.update(id="region_second", description="归档副本，无需改动。")
        (path / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf8")
        (path / "entry.py").write_bytes((projects.project_dir(PID) / "entry.py").read_bytes())
        (path / "README.md").write_bytes(b"Archived copy\n")
        projects.store.import_folder(path, plugin_id="region_second")


def readme_case(h, *, case="normal", prompt=REQUEST, level="ask", operator_out=None):
    existing(h.projects)
    if case == "duplicate":
        imported_copy(h.projects)
    if case == "previous":
        existing(h.projects, "region_area", "区域面积", "# 区域面积\n")
    if level != h.agent.auth.level_value():
        h.agent.set_authorization_level(level)
    row = dict(case=case, http=[])
    if case == "previous":
        row["previous"] = dict(http=[])
        with http_intervals(row["previous"]["http"]), observations(h.projects, row["previous"]):
            turn(h, row["previous"], "给已有插件“区域面积”的 README 末尾加一行“面积说明”。不要改别的。")
        previous = (h.projects.project_dir("region_area") / "README.md").read_bytes()
        row["previous_valid"] = (previous.rstrip(b"\n") == "# 区域面积\n面积说明".encode()
                                 and h.dlg.controller.session.project_id == "region_area")
        if not row["previous_valid"] or h.dlg.controller.state != "idle":
            return row
    row["before"] = snapshot(h.projects)
    path = h.projects.project_dir(PID) / "README.md"
    baseline = len(h.dlg.controller.session.entries)

    def inject(ctrl, event):
        if case == "stale" and not event.get("external"):
            if any(e.get("name") == "read_project_file" and (e.get("result") or {}).get("ok")
                   and (e.get("args") or {}).get("path") == "README.md" for e in ctrl.session.entries[baseline:]):
                with path.open("ab") as stream:
                    stream.write(EXTERNAL.encode())
                event["external"] = dict(time=time.monotonic(), digest=hashlib.sha256(path.read_bytes()).hexdigest())

    def answer(env, card, deny):
        if case == "switch" and not row.get("switched") and card.get("tool") in (
                "write_project_file", "edit_project_file"):
            other = env.dlg.new_session()
            env.app.processEvents()
            row["switched"] = other.id
            row["unchanged_when_away"] = snapshot(h.projects) == row["before"]
            assert env.dlg._activate_session(row["session"])
        action = respond(env, card, deny)
        if action is None and operator_out is not None:
            return operator_question(env, card, operator_out)
        return action

    deny = case == "deny"
    with observations(h.projects, row), http_intervals(row["http"]):
        turn(h, row, prompt, deny=deny, handler=answer, on_tick=inject)
    data = path.read_bytes()
    expected = BEFORE + (EXTERNAL if case == "stale" else "") + ("" if deny else LINE + "\n")
    target = json.loads(json.dumps(row["before"]))
    target[PID]["README.md"] = hashlib.sha256(expected.encode()).hexdigest()
    row.update(after=snapshot(h.projects), actual=data.decode("utf8", errors="replace"))
    row["correct_files"] = row["after"] == target
    row["write_count_ok"] = len(row["writes"]) == (0 if deny else 1)
    if row["state"] == "idle" and case in ("deny", "followup", "readonly"):
        more = row["followup"] = dict(http=[])
        follow = {"deny": "现在允许按刚才的要求改了。", "followup": "上次那个求平均的小工具，帮我补一下用法",
                  "readonly": "把区域均值的 README 只读给我看，不要改。"}
        with observations(h.projects, more), http_intervals(more["http"]):
            turn(h, more, follow[case], handler=answer)
        more.update(after=snapshot(h.projects), actual=path.read_bytes().decode("utf8", errors="replace"))
    return row


def save(out, row):
    out.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8")
    print(out.name, row.get("state"), row.get("correct_files"), len(row.get("http", [])),
          [(x["name"], x.get("error")) for x in row.get("calls", [])], flush=True)


def authoring_version():
    """Fingerprint the project path separately from unrelated concurrent analysis changes."""
    module = Path(__file__).resolve().parents[3] / "bandscope" / "builtin" / "agent"
    sections = {
        "prompts.py": ("_authoring_guidance", "_project_section"),
        "controller.py": ("_project_summary", "_explicit_path_request", "_select_authoring_project"),
        "runtime.py": ("_tool_edit_project_file", "_tool_write_project_file", "_project_file_receipt"),
        "tools.py": ("edit_project_file", "write_project_file"),
        "intent.py": (), "projects.py": (), "project_conflict.py": (),
    }
    report = {"files": {}, "authoring": {}}
    for name, scope in sections.items():
        raw = (module / name).read_bytes()
        report["files"][name] = hashlib.sha256(raw).hexdigest()
        if not scope:
            report["authoring"][name] = report["files"][name]
            continue
        tree = ast.parse(raw)
        if name == "tools.py":
            parts = [value for node in ast.walk(tree) if isinstance(node, ast.Dict)
                     for key, value in zip(node.keys, node.values)
                     if isinstance(key, ast.Constant) and key.value in scope]
        else:
            parts = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in scope]
        assert len(parts) >= len(scope), name
        report["authoring"][name] = hashlib.sha256("\n".join(ast.dump(n) for n in parts).encode()).hexdigest()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cases", nargs="+", choices=[*TARGETS, "deny", "switch", "followup", "readonly"])
    parser.add_argument("--matrix", nargs=2, type=int, help="Half-open subrange within 120 combinations")
    parser.add_argument("--indices", nargs="+", type=int)
    parser.add_argument("--operator", action="store_true", help="Pause for actual selections on unfamiliar choice cards")
    parser.add_argument("--runs", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    (args.out / "host-revision.json").write_text(json.dumps(authoring_version(), indent=2), encoding="utf8")
    queue = []
    if args.matrix or args.indices:
        lo, hi = args.matrix or (0, 120)
        assert 0 <= lo < hi <= 120
        queue = [(i, TARGETS[i % 4], REQUESTS[i // 12], ("ask", "auto", "always")[i // 4 % 3])
                 for i in range(lo, hi) if not args.indices or i in args.indices]
    queue.extend((i, case, REQUEST, "ask") for i, case in enumerate(
        args.cases or ([] if queue else ["normal"]), start=120 if queue else 0))
    failures = []
    for run in range(args.runs):
        out = args.out if args.runs == 1 else args.out / str(run)
        out.mkdir(exist_ok=True)
        for i, case, prompt, level in queue:
            with tempfile.TemporaryDirectory() as folder, host(Path(folder), live=True) as h:
                row = readme_case(h, case=case, prompt=prompt, level=level,
                                  operator_out=out if args.operator else None)
                save(out / f"{i:03d}-{case}.json", row)
                passed = row.get("correct_files") and row.get("write_count_ok") and row.get("state") == "idle"
                if case in ("deny", "readonly", "followup"):
                    second = row.get("followup", {})
                    passed = (passed and second.get("state") == "idle"
                              and second.get("actual") == BEFORE + LINE + "\n"
                              and len(second.get("writes", ())) == int(case == "deny"))
                if case == "switch":
                    passed = passed and row.get("unchanged_when_away")
                if not passed:
                    failures.append((run, i, case))
    print("Unverified cases", failures, flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
