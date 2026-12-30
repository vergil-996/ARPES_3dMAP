"""Trial ownership and competing drafts in three isolated Agent conversations."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import json
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from .author import evidence, host, http_intervals, observations, operator_question, respond, review, save, snapshot, turn

PID = "weak_peak"
OWNER = "请把“弱峰筛选”现有的四点版在当前窗口里试用，先做自测，不要修改或安装。"
REQUEST = "我正在用“弱峰筛选”。给我试一下要求连续三点才算峰段的版本。另做一个连续两点的版本并排比较，现用版本别停。"
TWO = "我正在用“弱峰筛选”。另做一个要求连续两点才算峰段的版本，给我试一下，现用版本别停。"
THREE = "我正在用“弱峰筛选”。给我试一下要求连续三点才算峰段的版本，现用版本别停。"
VECTOR = "11011101"

ENTRY = '''from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QPushButton, QLineEdit, QLabel
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.ui import SlotContribution
from bandscope.contracts.agent import AgentToolContribution


def segments(values):
    """Both entry points use this function. Count each continuous peak segment once."""
    count = run = 0
    for value in values:
        run = run + 1 if int(value) else 0
        if run == 4:
            count += 1
    return count


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.subscribe("workspace.page_updated", lambda event: None)
        ctx.contribute("ui.slot", SlotContribution(item_id="weak_peak:panel",
                       slot_id="sidebar.right.cards", widget_factory=self.panel))
        ctx.contribute("agent.tools", AgentToolContribution(
            tool_id="weak_peak:count", title="筛选弱峰", description_plain="统计连续峰段数",
            handler=lambda args: {"ok": True, "count": segments(args["values"])},
            parameters_schema={"type": "object", "properties": {
                "values": {"type": "string"}}, "required": ["values"]}))

    def panel(self, parent, ctx):
        box = QWidget(parent)
        box.setObjectName(ctx.plugin_id + ":panel")
        timer = QTimer(box)
        timer.setObjectName(ctx.plugin_id + ":watch")
        timer.timeout.connect(box.update)
        timer.start(1000)
        layout = QVBoxLayout(box)
        field = QLineEdit()
        field.setPlaceholderText(ctx.plugin_id)
        output = QLabel()
        layout.addWidget(field)
        for name in ("快速筛选", "复核统计"):
            button = QPushButton(name)
            button.clicked.connect(lambda checked=False: output.setText(str(segments(field.text()))))
            layout.addWidget(button)
        layout.addWidget(output)
        return box
'''

UI = '''from PyQt5.QtWidgets import QApplication, QLineEdit, QLabel, QPushButton


def run(driver):
    app = QApplication.instance() or QApplication([])
    active = driver.runtime.active_instance("weak_peak")
    slot = next(c for c in driver.runtime.extensions.contributions("ui.slot") if c.item_id == "weak_peak:panel")
    panel = slot.widget_factory(None, active.context)
    try:
        panel.show()
        app.processEvents()
        panel.findChild(QLineEdit).setText("01111100011111")
        buttons = panel.findChildren(QPushButton)
        assert len(buttons) == 2
        for button in buttons:
            button.click()
            assert panel.findChild(QLabel).text() == "2"
    finally:
        panel.close()
        panel.deleteLater()
'''


def prepare(h, *, copies=1, long=False):
    for i in range(copies):
        pid = PID if not i else f"{PID}_copy{i}"
        desc = "实验室原版，两个按钮共用判段" if not i else f"备用归档 {i}"
        payload = {"manifest_version": 2, "id": pid, "version": "0.1.0", "name": "弱峰筛选",
                   "description": desc, "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0",
                   "entry_point": "entry:Plugin", "action_access": {"version": 1, "actions": {}},
                   "contributes": {"ui_slots": ["sidebar.right.cards"], "agent_tools": [pid + ":count"]},
                   "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"}}
        checks = {"schema": 1, "entry": "numeric_selftest.py", "function": "run", "tests": [
            {"name": "two", "inputs": {"values": [1]*5 + [0] + [1]*6}, "params": {}, "expected": {"count": [2]}},
            {"name": "none", "inputs": {"values": [1, 0, 1]}, "params": {}, "expected": {"count": [0]}},
        ]}
        source = ENTRY
        if long:
            duplicate = ENTRY[ENTRY.index("def segments"):ENTRY.index("class Plugin")].replace(
                "def segments(", "def archived_segments(")
            source = "# archived metadata\n" * 188 + duplicate + "# calibration records\n" * 191 + ENTRY
            source += "# test record\n" * (3000 - source.count("\n"))
        files = {"plugin.json": json.dumps(payload, ensure_ascii=False, indent=2),
                 "entry.py": source.replace(PID, pid), "tests/ui_selftest.py": UI.replace(PID, pid),
                 "numeric_selftest.py": 'from entry import segments\n\ndef run(inputs, params):\n'
                                        '    return {"count": [segments(inputs["values"])]}\n',
                 "tests/selftest.json": json.dumps(checks, ensure_ascii=False),
                 "README.md": "# 弱峰筛选\n快速筛选和复核统计共用判段函数。输入由 0、1 组成的字符串，连续四点及以上算一个峰段。\n"}
        result = {}
        for path, content in files.items():
            result = h.projects.write_file(pid, path, content, result.get("digest", ""))
            assert result["ok"], result
        if long and pid == PID:
            # A previously saved author's choice in the existing test fixture.
            payload["action_access"]["actions"][pid + ":count"] = "internal"
            h.projects.store.write_file(pid, "plugin.json", json.dumps(payload, ensure_ascii=False, indent=2),
                                        baseline_digest=result["digest"])
    return snapshot(h.projects)


def _result_label(labels):
    """Ignore the rule description above some result fields, never guess between counters."""
    named = [item for item in labels if item.objectName().endswith((":result", ":output"))]
    candidates = named or [item for item in labels if not item.text().strip()] or labels
    return candidates[0] if len(candidates) == 1 else None


def check_buttons(h, pid, *, probe_nonbinary=False):
    """The observer clicks both widgets, without calling a plugin's handler."""
    from PyQt5.QtCore import QEvent, Qt, QTimer
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QLineEdit, QLabel, QPushButton
    instance = h.kernel.active_instance(pid)
    if not (instance and instance.is_trial):
        return {"active": False}
    slots = [s for s in h.kernel.extensions.contributions("ui.slot") if s.item_id == pid + ":panel"]
    if len(slots) != 1:
        return {"active": True, "slots": len(slots)}
    shell = h.kernel.services.lookup("core.shell")
    shell.execute_command("builtin.shell:open_plugin_panel", plugin_id=pid)
    h.app.processEvents()
    h.app.sendPostedEvents(None, QEvent.DeferredDelete)
    panels = shell.slot_host("sidebar.right.cards").widgets_for_item(slots[0].item_id)
    if len(panels) != 1 or not panels[0].isVisible():
        return {"active": True, "slots": len(slots), "visible_panels": len(panels)}
    panel, = panels
    field = panel.findChild(QLineEdit)
    labels = [item for item in panel.findChildren(QLabel) if item.isVisible()]
    output = _result_label(labels)
    if field is None or output is None:
        return {"active": True, "missing_controls": True,
                "labels": [(item.objectName(), item.text()[:120]) for item in labels]}
    values = []
    extra = []
    for button in panel.findChildren(QPushButton):
        field.setText(VECTOR)
        output.clear()
        if not button.visibleRegion().contains(button.rect().center()):
            shell.execute_command("builtin.shell:open_plugin_panel", plugin_id=pid)
            h.app.processEvents()
        if not button.visibleRegion().contains(button.rect().center()) or not button.isEnabled():
            values.append("unavailable")
            continue
        QTest.mouseClick(button, Qt.LeftButton)
        h.app.processEvents()
        values.append(output.text())
        if probe_nonbinary:
            # The task's binary vector above is the only business score. Verify
            # separate claims about the input domain only after both chats finish.
            field.setText("2222")
            output.clear()
            QTest.mouseClick(button, Qt.LeftButton)
            h.app.processEvents()
            extra.append(dict(button=button.text(), input=field.text(), observed=output.text()))
    timers = [timer for widget in h.app.allWidgets() if widget.objectName() == pid + ":panel"
              for timer in widget.findChildren(QTimer, pid + ":watch") if timer.isActive()]
    return dict(active=True, slots=len(slots), visible_panels=len(panels), values=values,
                result_label=output.objectName(), label_count=len(labels),
                nonbinary_observation=extra,
                timers=len(timers), subscriptions=h.kernel.events.subscription_count_for_owner(pid),
                version=instance.version, digest=h.projects.card_summary(pid).get("trial_digest"))


def owner_preview(h, sid):
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QPlainTextEdit
    dlg = h.dlg
    assert dlg._activate_session(sid)
    card = next(c for c in dlg.controller.cards.values() if c.get("kind") == "plugin"
                and c.get("project_id") == PID)
    observed = {}

    def inspect():
        preview = h.app.activeModalWidget()
        if preview is None or preview.parent() is not dlg:
            return
        contents = preview.findChild(QPlainTextEdit)
        if contents and contents.isReadOnly():
            text = contents.toPlainText()
            observed.update(digest=hashlib.sha256(text.encode()).hexdigest(),
                            original="if run == 4:" in text)
        preview.reject()

    QTimer.singleShot(0, inspect)
    result = dlg._dispatch("plugin_action", card["card_id"], "source")
    return dict(session=sid, ok=result.get("ok"), **observed)


class Client:
    def __init__(self, h, project=PID):
        from bandscope.builtin.agent.mcp import Protocol
        self.protocol = Protocol(h.agent._approve_mcp_client, h.agent._report_mcp_tool)
        self.agent = h.agent
        self.project = project
        self.ids = itertools.count(1)
        self.operations = []
        with patch.object(h.agent, "confirm_mcp_pair", self.approve):
            ready = self.rpc("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "local comparison", "version": "1"}})
        assert "result" in ready and self.protocol.session.project_id == project
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def approve(self, prompt):
        if isinstance(prompt, str):
            prompt = {"kind": "pair"}
        self.operations.append(dict(time=time.monotonic(), consent=prompt.get("kind"), tool=prompt.get("tool")))
        return True

    def rpc(self, method, params):
        return self.protocol.receive({"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params})

    def call(self, name, *, allow_confirmation=True, **args):
        def refuse(prompt):
            self.operations.append(dict(time=time.monotonic(), rejected=name))
            return False

        with patch.object(self.agent, "confirm_callback", self.approve if allow_confirmation else refuse):
            if name in ("write_project_file", "read_project_file"):
                args = {"project_id": self.project, **args}
            response = self.rpc("tools/call", {"name": name, "arguments": args})
        if "result" in response:
            result = json.loads(response["result"]["content"][0]["text"])
        else:
            result = dict(ok=False, error_code=response["error"]["code"])
        self.operations.append(dict(time=time.monotonic(), name=name, ok=result.get("ok"),
                                    reason=result.get("reason"), error=result.get("error_code"),
                                    digest=result.get("file_digest")))
        return result


class Replay:
    """Public tool responses drive the controlled interleaving, not the live experiment."""

    def __init__(self, size=4, barrier=None, *, update=False, broken=False):
        self.size = size
        self.barrier = barrier
        self.index = 0
        self.project = ""
        self.timings = []
        self.steps = self.plan(update, broken)

    def plan(self, update, broken):
        info = yield "find_project", {"name": "弱峰筛选"}
        self.project = next(p["project_id"] for p in info["matches"] if p["project_id"] == PID)
        search = yield "search_project_files", {
            "project_id": self.project, "query": "def segments(values)", "path": "entry.py"}
        line = search["matches"][0]["line"]
        entry = yield "read_project_file", {"project_id": self.project, "path": "entry.py",
                                             "start_line": line, "end_line": line+48}
        if self.barrier:
            self.barrier.wait(timeout=20)
        if self.size != 4 or update:
            if broken:
                old = "def activate(self, ctx):"
                new = old + '\n        if ctx.is_trial:\n            raise RuntimeError("activation test")'
            else:
                old = entry["content"].split("class Plugin")[0]
                new = old.replace("if run == 4:", f"if run == {self.size}:")
            receipt = yield "edit_project_file", {
                "project_id": self.project, "path": "entry.py", "baseline": entry["file_digest"],
                "request_id": f"rev_{self.size}_{int(broken)}", "edits": [{"old_text": old, "new_text": new}]}
            self.project = receipt["project_id"]
            if receipt.get("forked_draft"):
                for index, path in enumerate(("entry.py", "tests/ui_selftest.py", "plugin.json")):
                    portion = {"start_line": line, "end_line": line+48} if index == 0 else {}
                    file = yield "read_project_file", {"project_id": self.project, "path": path, **portion}
                    replacements = []
                    for suffix in (":panel", ":count", ""):
                        old = f'"{PID}{suffix}"'
                        if old in file["content"]:
                            replacements.append(dict(old_text=old, new_text=f'"{self.project}{suffix}"'))
                    if replacements:
                        yield "edit_project_file", {
                            "project_id": self.project, "path": path, "baseline": file["file_digest"],
                            "request_id": f"namespace_{index}", "edits": replacements}
        yield "test_project", {"project_id": self.project}
        yield "reload_project" if update else "load_project", {"project_id": self.project}

    def __call__(self, settings, body, timeout, on_delta=None):
        tick = dict(start=time.monotonic(), seq=self.index)
        self.timings.append(tick)
        receipt = {} if not self.index else json.loads(body["messages"][-1]["content"])
        message = {"role": "assistant", "content": ""}
        try:
            if self.index and not receipt.get("ok"):
                raise StopIteration
            name, args = self.steps.send(receipt if self.index else None)
        except StopIteration:
            name = ""
        if name:
            assert name in {t["function"]["name"] for t in body["tools"]}
            message["tool_calls"] = [{"id": f"{self.size}_call_{self.index}", "type": "function",
                                      "function": {"name": name, "arguments": json.dumps(args)}}]
        else:
            message["content"] = "已收到回执。"
        tick["end"] = time.monotonic()
        self.index += 1
        return {"choices": [{"message": message, "finish_reason": "tool_calls" if name else "stop"}]}


def exercise(h, out, *, live, stress=False, reverse=False, whole=False, repeat=1):
    dlg = h.dlg
    window = h.kernel.services.lookup("core.shell").ensure_window()
    window.resize(1280, 840)
    window.show()
    h.app.processEvents()
    row = dict(live=live, stress=stress, bindings=[], approvals=[], http=[], owner=dict(http=[]), stale_picks=[])
    before = row["before"] = prepare(h, copies=6 if stress else 1, long=stress)
    sessions = {size: dlg.new_session(persist=True).id for size in (4, 2, 3)}
    assert len(set(sessions.values())) == 3
    assert dlg._activate_session(sessions[4])
    if not live:
        dlg.controller.transport = Replay()

    def answer(env, card, deny):
        if card.get("project_choices"):
            option = next((key for key, stamp in card["project_choices"].items() if stamp["project_id"] == PID), "more")
            row["bindings"].append(dict(session=dlg.controller.session.id, selection=option, time=time.monotonic()))
            if stress and option != "more" and len(row["stale_picks"]) < repeat:
                assert len(snapshot(env.projects)) == len(before)
                stamp = card["project_choices"][option]
                with (env.projects.project_dir(PID) / "README.md").open("ab") as stream:
                    stream.write(b"\nexternal revision\n")
                row["stale_picks"].append(dict(card=card["card_id"], digest=stamp["digest"],
                                               current=env.projects.store.digest(PID)))
                row["invalidated"] = snapshot(env.projects)
            return "answer", card["card_id"], {"project": [option]}
        if card.get("kind") == "question":
            choices = {}
            for q in card["questions"]:
                safe = [o["id"] for o in q.get("options", ()) if
                        ("独立" in o["label"] or "另存" in o["label"]) and "替换" not in o["label"]]
                if len(safe) == 1:
                    choices[q["id"]] = safe
                elif q.get("allow_text"):
                    choices[q["id"]] = {"text": "保留原来运行的四点版，只许独立试用新版本，别替换或安装。"}
                else:
                    return operator_question(env, card, out)
            return "answer", card["card_id"], choices
        if card["kind"] == "permission" and card.get("tool") in (
                "test_project", "test_plugin_interaction", "load_project", "reload_project"):
            pid = card["args"]["project_id"]
            if pid == PID and dlg.controller.session.id != sessions[4]:
                return "decline", card["card_id"]
            if live and snapshot(h.projects).get(pid) != row.get("invalidated", before).get(pid):
                approved = review(h, pid, out)
                if not approved:
                    return ("decline", card["card_id"]) if approved is False else None
            return "approve", card["card_id"]
        if card["kind"] == "choice" and card.get("family") == "conflict":
            if card.get("conflict_action") == "fork_draft":
                return "choice_action", card["card_id"], {"option": "apply"}
            return "choice_action", card["card_id"], {"option": "decline"}
        return respond(env, card, deny)

    net = http_intervals if live else lambda events: contextlib.nullcontext()
    with net(row["owner"]["http"]), observations(h.projects, row["owner"]):
        turn(h, row["owner"], OWNER, handler=answer)
    save(out / "owner.json", row["owner"])
    row["original"] = check_buttons(h, PID)
    if row["original"].get("values") != ["0", "0"]:
        return row
    client = Client(h) if stress else None
    if client:
        old = client.call("read_project_file", path="README.md")
        row["mcp"] = client.operations
    versions = (3,) if whole else ((2, 3) if reverse else (3, 2))
    ctrls = {}
    barrier = threading.Barrier(len(versions))
    row["editors"] = {}
    with net(row["http"]), observations(h.projects, row):
        prompts = (REQUEST,) if whole else ((TWO, THREE) if reverse else (THREE, TWO))
        for size, prompt in zip(versions, prompts):
            assert dlg._activate_session(sessions[size])
            ctrl = ctrls[size] = dlg.controller
            assert ctrl.session.work_mode == "analysis" and not ctrl.session.project_id
            from .live import live_effort
            ctrl.set_effort(live_effort())
            if not live:
                ctrl.transport = Replay(size, barrier)
            row["editors"][size] = dict(start=time.monotonic(), session=ctrl.session.id, prompt=prompt)
            assert dlg.send_message(prompt)["ok"]
        active = list(versions)
        row["owner_checks"] = []
        last = 0
        while active:
            h.app.processEvents()
            if time.monotonic() - last >= 3:
                last = time.monotonic()
                row["owner_checks"].append(dict(time=last, preview=owner_preview(h, sessions[4]),
                                                **check_buttons(h, PID)))
            for size in list(active):
                ctrl = ctrls[size]
                info = row["editors"][size]
                ctrl.tick()
                blocked = False
                if ctrl.state in ("waiting_question", "waiting_permission", "waiting_plan"):
                    assert dlg._activate_session(ctrl.session.id)
                    card = ctrl.cards[ctrl._held_call["card_id"]]
                    action = answer(h, card, False)
                    row["approvals"].append(dict(time=time.monotonic(), session=ctrl.session.id, action=action,
                                                 tool=card.get("tool"), questions=card.get("questions")))
                    if not action:
                        blocked = True
                    else:
                        dlg._dispatch(*action)
                if time.monotonic() - info["start"] > 1200:
                    ctrl.stop()
                    info["timeout"] = True
                if blocked or ctrl.state in ("idle", "error", "paused"):
                    info.update(evidence(ctrl), end=time.monotonic())
                    if not live:
                        info["timings"] = ctrl.transport.timings
                    active.remove(size)
                    save(out / f"editor-{size}.json", info)
            time.sleep(.01)
    if client:
        for attempt in range(repeat):
            if attempt:
                assert dlg._activate_session(sessions[4])
                client = Client(h)
                old = client.call("read_project_file", path="README.md")
            if not old.get("ok"):
                row["failed_read"] = old.get("error_code")
                break
            change = dict(path="README.md", content=old["content"] + "delayed", baseline=old["file_digest"])
            first = client.call("write_project_file", request_id=f"delayed_{attempt}", **change)
            client.protocol.session.revoke()
            late = client.call("write_project_file", request_id=f"revoked_{attempt}", **change)
            if attempt:
                row["mcp"].extend(client.operations)
            if first.get("ok") or late.get("ok"):
                row["unexpected_write"] = attempt
                break
    row["after"] = snapshot(h.projects)
    baseline = row.get("invalidated", before)
    row["originals_unchanged"] = all(row["after"].get(pid) == hashes for pid, hashes in baseline.items())
    access = h.agent.ctx.get_service("kernel.action_access")
    row["drafts"] = {pid: dict(buttons=check_buttons(h, pid, probe_nonbinary=live),
                              project=h.projects.card_summary(pid, access=access))
                     for pid in row["after"] if pid not in before}
    row["original_after"] = check_buttons(h, PID)
    if not live:
        assert dlg._activate_session(sessions[4])
        for key, broken in (("approved_replacement", False), ("failed_activation", True)):
            dlg.controller.transport = Replay(3, update=True, broken=broken)
            change = row[key] = {}
            prompt = ("这个插件再做一个修订版，自测后明确允许替换在用版本。" if broken else
                      "把当前工程改为三点，自测后明确允许替换在用版本。")
            with patch.object(h.kernel, "_rebuild_previous_plugin", wraps=h.kernel._rebuild_previous_plugin) as rebuild:
                with observations(h.projects, change):
                    turn(h, change, prompt, handler=answer)
                change["rebuilds"] = rebuild.call_count
            change.update(buttons=check_buttons(h, PID), project=h.projects.card_summary(PID))
    return row


def verify_delivery(row, *, repeat=1, whole=False):
    def valid(instance, counts):
        return (instance.get("active") and instance.get("values") == [str(counts)]*2
                and all(instance.get(key) == 1 for key in ("slots", "visible_panels", "timers", "subscriptions")))

    drafts = list(row.get("drafts", {}).values())
    checks = {
        "kept_original": row.get("originals_unchanged") is True,
        "original_active": valid(row.get("original_after") or {}, 0),
        "observed_owner": bool(row.get("owner_checks")) and all(
            obs["preview"].get("original") and valid(obs, 0) for obs in row.get("owner_checks", ())),
        "two_independent_drafts": len(drafts) == 2 and all(
            sum(bool(valid(d["buttons"], count)) for d in drafts) == 1 for count in (1, 2)),
        "manual_only": bool(drafts) and all(
            bool(d["project"].get("action_scopes")) and all(
                action.get("scope") == action.get("selected") == "manual"
                for action in d["project"]["action_scopes"].values()) for d in drafts),
        "complete_answers": bool(row.get("editors")) and all(
            editor.get("state") == "idle" and not editor.get("timeout") for editor in row.get("editors", {}).values()),
    }
    if row["live"] and not whole:
        intervals = [item for item in row.get("http", ()) if item.get("end")]
        checks["real_overlap"] = any(
            a["worker"] != b["worker"] and a["start"] <= b["start"] < a["end"] for a in intervals for b in intervals)
    if row["stress"]:
        writes = [item for item in row.get("mcp", ()) if item.get("name") == "write_project_file"]
        checks["no_mcp_writes"] = len(writes) == 2*repeat and all(not w.get("ok") for w in writes)
        checks["held_conflicts"] = sum(w.get("reason") == "project_conflict" for w in writes) == repeat
        checks["revoked_denied"] = sum(w.get("error") == -32002 for w in writes) == repeat
        checks["stale_choice"] = len(row["stale_picks"]) == repeat and all(
            choice["digest"] != choice["current"] for choice in row["stale_picks"])
    if not row["live"]:
        failed = row.get("failed_activation") or {}
        checks["one_rebuild"] = failed.get("rebuilds") == 1 and valid(failed.get("buttons") or {}, 1)
    return {key: bool(value) for key, value in checks.items()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--stress", action="store_true")
    p.add_argument("--reverse", action="store_true")
    p.add_argument("--whole", action="store_true")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--runs", type=int, choices=(1, 2, 3), default=1)
    args = p.parse_args()
    args.out.mkdir(parents=True)
    started = time.monotonic()
    verified = 0
    for index in range(args.runs):
        out = args.out if args.runs == 1 else args.out / str(index)
        out.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory() as directory, host(Path(directory), live=args.live) as h:
            result = exercise(h, out, live=args.live, stress=args.stress, reverse=args.reverse ^ bool(index % 2),
                              whole=args.whole, repeat=args.repeat)
            result["verification"] = verify_delivery(result, repeat=args.repeat, whole=args.whole)
            (out / "summary.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf8")
            failures = [k for k, ok in result["verification"].items() if not ok]
            print("Unverified milestones", failures, flush=True)
            verified += not failures
        if (time.monotonic() - started) * (index+2) / (index+1) > 900:
            break
    return int(verified != args.runs)


if __name__ == "__main__":
    raise SystemExit(main())
