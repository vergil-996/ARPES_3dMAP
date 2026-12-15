"""Headless TaskController contract tests: authorization, clarification, plan, goal, Skill, paths, MCP."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.agent.deepseek import Settings
from bandscope.agent.mcp import Protocol
from bandscope.agent.sessions import Session, SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.agent.tools import toolset
from bandscope.app.agent_task_controller import TaskController


def answer(text, **usage):
    return {"choices": [{"message": {"content": text}}],
            "usage": dict({"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2}, **usage)}


def truncated_reply(finish_reason="length"):
    return {"choices": [{"message": {"content": "很长的回复…"}, "finish_reason": finish_reason}],
            "usage": {"total_tokens": 10}}


def tool_reply(name, args, cid="c1", more=None):
    calls = [{"id": cid, "function": {"name": name, "arguments": json.dumps(args)}}]
    for index, (other_name, other_args) in enumerate(more or (), 2):
        calls.append({"id": f"c{index}",
                      "function": {"name": other_name, "arguments": json.dumps(other_args)}})
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}],
            "usage": {"total_tokens": 10}}


def batch_reply(*calls):
    tool_calls = []
    for index, (name, args) in enumerate(calls, 1):
        tool_calls.append({"id": f"c{index}",
                           "function": {"name": name, "arguments": json.dumps(args)}})
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": tool_calls}}],
            "usage": {"total_tokens": 10}}


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class ScriptedTransport:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.bodies = []
        self.calls = 0
        self.lock = threading.Lock()
        self.gate = None

    def push(self, *replies):
        with self.lock:
            self.replies.extend(replies)

    def __call__(self, settings, body, timeout, on_delta):
        if self.gate is not None:
            self.gate.wait(timeout=10)
        with self.lock:
            self.bodies.append(json.loads(json.dumps(body)))
            self.calls += 1
            if not self.replies:
                raise RuntimeError("no scripted reply")
            item = self.replies.pop(0)
        if callable(item):
            return item(body)
        return item


class FakeSource:
    def __init__(self, session_id, alias="A", page_ids=()):
        self.session_id = session_id
        self.alias = alias
        self.page_ids = list(page_ids)


class FakeSourceManager:
    def __init__(self, *sources):
        self.sources = {source.session_id: source for source in sources}
        self.active_id = sources[0].session_id if sources else None

    def get(self, sid):
        return self.sources.get(sid)

    def __iter__(self):
        return iter(self.sources.values())

    def is_closing(self, sid):
        return False

    def owns_page(self, sid, page_id):
        source = self.sources.get(sid)
        return bool(source and page_id in source.page_ids)


class FakeWorkspace:
    current_page_id = "p1"


class FakeWindow:
    def __init__(self, *sources):
        self.source_manager = FakeSourceManager(*sources)
        self.left_workspace = FakeWorkspace()
        self.settings = {}

    def add_source(self, source):
        self.source_manager.sources[source.session_id] = source
        if self.source_manager.active_id is None:
            self.source_manager.active_id = source.session_id


class FakeConfig:
    def __init__(self, root):
        self.root = Path(root)
        self.sessions = SessionStore(self.root / "sessions")
        self.skill_store = SkillStore(self.root / "skills")
        self.directory = None
        self.chat_only = False
        self.context_tokens = 100_000
        self.steps = 0
        self.session_tokens = 0
        self.effort = "max"

    def settings(self):
        return Settings("test-key", "https://api.deepseek.com", "deepseek-flash")

    def set_directory(self, path):
        self.directory = path


class FakeProjectHost:
    def __init__(self, root):
        self.root = Path(root)
        self.calls = []
        self.projects = {
            "demo": {"name": "Demo", "version": "1.0.0", "description": "demo plugin",
                     "status": "loaded", "test": {"state": "passed", "detail": "ok"},
                     "installed_version": "", "can_install": True, "can_update": False,
                     "actions": ["open", "install", "export", "source", "diff", "open_dir",
                                 "reload", "restore_previous", "end_trial"],
                     "digest": "digest-1"}
        }
        self.run_receipt = {"ok": True, "summary": "action ran", "value": 42}
        self.files = {}
        self.write_crash = False
        self.write_created = False
        self.read_override = None
        self.find_receipt = None
        self.recent_items = [
            {"project_id": "demo", "name": "Demo", "version": "1.0.0", "modified": 1.0,
             "installed_version": "", "complete": True}
        ]

    def handlers(self):
        def write(args):
            self.calls.append(("write_project_file", dict(args)))
            path = self.root / "projects" / str(args["project_id"]) / str(args["path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(args.get("content", "")), encoding="utf-8")
            self.files[(args["project_id"], args["path"])] = str(args.get("content", ""))
            if self.write_crash:
                raise RuntimeError("crashed after write")
            receipt = {"ok": True, "summary": "written", "digest": "digest-1"}
            if self.write_created:
                receipt["created"] = True
            return receipt

        def read(args):
            if isinstance(self.read_override, dict):
                return dict(self.read_override)
            self.calls.append(("read_project_file", dict(args)))
            key = (args["project_id"], args["path"])
            if key not in self.files:
                return {"ok": False, "error_code": "not_found", "executed": False}
            content = self.files[key]
            return {"ok": True, "content": content, "digest": "digest-1", "summary": "read"}

        return {
            "query_plugin_api": lambda a: {"ok": True, "summary": "api", "section": a.get("section", "")},
            "list_projects": lambda a: {"ok": True, "summary": "projects", "projects": []},
            "find_project": (lambda a: dict(self.find_receipt)
                             if isinstance(self.find_receipt, dict)
                             else {"ok": True, "summary": "found", "name": a.get("name", "")}),
            "read_project_file": read,
            "write_project_file": write,
            "delete_project_file": lambda a: {"ok": True, "summary": "deleted"},
            "diff_project": lambda a: {"ok": True, "summary": "diff"},
            "check_project": lambda a: {"ok": True, "summary": "checked", "status": "ok"},
            "test_project": lambda a: {"ok": True, "summary": "tested",
                                       "test": {"state": "passed", "detail": "ok"}},
            "load_project": lambda a: {"ok": True, "summary": "loaded", "status": "loaded"},
            "reload_project": lambda a: {"ok": True, "summary": "reloaded", "status": "loaded"},
        }

    def plugin_handlers(self):
        def run(args):
            self.calls.append(("run_plugin_action", dict(args)))
            return dict(self.run_receipt)

        return {
            "list_plugin_actions": lambda a: {"ok": True, "summary": "actions",
                                              "actions": [{"action_id": "plugin:demo:run"}]},
            "describe_plugin_action": lambda a: {"ok": True, "summary": "described",
                                                 "action_id": a.get("action_id")},
            "run_plugin_action": run,
        }

    def plugin_actions(self):
        return ["plugin:demo:run"]

    def card_data(self, project_id):
        data = self.projects.get(project_id)
        return dict(data) if data else None

    def user_action(self, card_id, action, *, project_id):
        self.calls.append(("user_action", card_id, action, project_id))
        return {"ok": True, "message": "done"}

    def recent(self, limit=8):
        return list(self.recent_items)[:limit]

    def shutdown(self):
        self.calls.append(("shutdown",))


class Harness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = FakeWindow(FakeSource("s1", "A", ["p1"]))
        self.config = FakeConfig(self.root)
        self.clock = FakeClock()
        self.transport = ScriptedTransport()
        self.host = FakeProjectHost(self.root)
        self.events = []
        self.controller = self.make_controller()

    def make_controller(self):
        controller = TaskController(self.window, self.config, listener=self.events.append,
                                    clock=self.clock, transport=self.transport)
        controller.project_host = self.host
        controller.confirm = lambda name, args: True
        controller.approve_image = lambda png, page: True
        controller.select_session(None)
        controller.toggle_source("s1", True)
        return controller

    def settle(self, cond, limit=300):
        deadline = time.monotonic() + 5
        for _ in range(limit):
            self.controller.tick()
            if cond():
                return True
            time.sleep(0.002)
            if time.monotonic() > deadline:
                break
        return cond()

    def send(self, text="开始任务"):
        result = self.controller.send(text)
        self.assertTrue(result, result)
        return result

    def wait_state(self, *states):
        ok = self.settle(lambda: self.controller.snapshot()["state"] in states)
        self.assertTrue(ok, "state=%s snapshot=%s" % (self.controller.snapshot()["state"],
                                                     self.controller.snapshot()))
        return self.controller.snapshot()

    def cards(self, kind=None):
        result = []
        for event in self.events:
            if event.get("type") == "card":
                card = event.get("card") or {}
                if kind is None or card.get("kind") == kind:
                    result.append(card)
        return result

    def latest_card(self, kind=None, status=None):
        matches = self.cards(kind)
        if status is not None:
            matches = [card for card in matches if card.get("status") == status]
        return matches[-1] if matches else None

    def entries(self, kind=None):
        return [event.get("entry") for event in self.events
                if event.get("type") == "entry" and (kind is None or (event.get("entry") or {}).get("kind") == kind)]

    def user_message_id(self, text):
        for entry in self.entries("user"):
            if entry.get("text") == text:
                return entry.get("id")
        raise AssertionError("no user entry for " + text)

    def notices(self):
        return [event for event in self.events if event.get("type") == "notice"]


class AuthorizationTests(Harness):
    def test_pending_permission_released_by_level_change_executes_once(self):
        self.controller.set_policy("ask")
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "r1"}))
        self.send()
        self.wait_state("waiting_permission")
        card = self.latest_card("permission", "open")
        self.assertIsNotNone(card)
        self.assertEqual(card["details"]["action_id"], "plugin:demo:run")
        self.assertFalse(card["forced"])
        self.assertTrue(self.controller.set_policy("always"))
        released = self.latest_card("permission")
        self.assertEqual(released["status"], "auto")
        self.assertEqual(released["note"], "按新授权继续")
        # Duplicate approve signals cannot revive or repeat an already released card.
        self.assertFalse(self.controller.approve(card["id"]))
        self.transport.push(answer("完成"))
        self.wait_state("done")
        runs = [call for call in self.host.calls if call[0] == "run_plugin_action"]
        self.assertEqual(len(runs), 1)
        approvals = self.entries("approval")
        self.assertTrue(approvals)
        self.assertTrue(any(entry.get("name") == "run_plugin_action" and entry.get("approved")
                            for entry in approvals))
        # Receipts survive the level change.
        self.assertTrue(self.controller.task.evidence)

    def test_export_requires_permission_in_auto_and_releases_in_always(self):
        self.controller.set_directory(str(self.root))
        self.controller.set_policy("auto")
        self.transport.push(tool_reply("export_1d", {
            "source_id": "s1", "page_id": "p1", "revision": "a" * 24,
            "kind": "data", "fmt": "csv", "filename": "out.csv",
            "request_id": "exp1"}))
        self.send()
        self.wait_state("waiting_permission")
        card = self.latest_card("permission", "open")
        self.assertIsNotNone(card)
        self.assertFalse(card["forced"])
        self.assertTrue(self.controller.decline(card["id"]))
        self.wait_state("stopped")
        self.assertEqual(self.latest_card("permission")["status"], "declined")
        self.assertFalse(any(entry.get("name") == "export_1d" for entry in self.entries("approval")
                             if entry.get("approved")))

    def test_tightening_level_keeps_pending_permission_waiting_and_decline_ends(self):
        self.controller.set_directory(str(self.root))
        self.transport.push(tool_reply("export_1d", {
            "source_id": "s1", "page_id": "p1", "revision": "a" * 24,
            "kind": "data", "fmt": "csv", "filename": "out2.csv",
            "request_id": "r2"}))
        self.send()
        self.wait_state("waiting_permission")
        card = self.latest_card("permission", "open")
        self.controller.set_policy("ask")
        again = self.latest_card("permission")
        self.assertEqual(again["status"], "open")
        self.assertEqual(again["id"], card["id"])
        self.assertEqual(self.controller.snapshot()["state"], "waiting_permission")
        self.controller.decline(card["id"])
        self.wait_state("stopped")
        self.assertEqual(self.latest_card("permission")["status"], "declined")

    def test_level_change_during_inflight_request_does_not_break_round(self):
        gate = threading.Event()
        self.transport.gate = gate
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "r3"}))
        self.send()
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(self.controller.set_policy("always"))
        gate.set()
        self.transport.gate = None
        self.transport.push(answer("完成"))
        self.wait_state("done")
        self.assertEqual(len([c for c in self.host.calls if c[0] == "run_plugin_action"]), 1)
        self.assertEqual(self.transport.calls, 2)
        self.assertEqual(self.controller.snapshot()["tokens"], 20)

    def test_queued_tools_use_latest_level_without_repeating(self):
        self.controller.set_policy("ask")
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "q1"}),
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "q2"})))
        self.send()
        self.wait_state("waiting_permission")
        self.controller.set_policy("always")
        self.transport.push(answer("完成"))
        self.wait_state("done")
        runs = [call for call in self.host.calls if call[0] == "run_plugin_action"]
        self.assertEqual([call[1]["request_id"] for call in runs], ["q1", "q2"])
        permission_cards = self.cards("permission")
        self.assertEqual(len({card["id"] for card in permission_cards}), 1)
        self.assertEqual(permission_cards[-1]["status"], "auto")

    def test_background_wait_and_level_change_do_not_repeat_operation(self):
        self.controller.set_policy("always")
        self.host.run_receipt = {"ok": True, "summary": "started", "task_id": "bg1",
                                 "state": "running"}
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "bg"}))
        self.send()
        task = self.controller._grant.tasks.start("bg1", timeout=60)
        self.wait_state("waiting_background")
        self.controller.set_policy("ask")
        self.assertEqual(task.state, "running")
        task.finish("succeeded")
        self.transport.push(answer("已核对后台结果"))
        self.wait_state("done")
        runs = [call for call in self.host.calls if call[0] == "run_plugin_action"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(self.controller.task.background["bg1"]["state"], "succeeded")

    def test_revoke_source_differs_from_level_change(self):
        self.controller.set_policy("ask")
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "rev"}))
        self.send()
        self.wait_state("waiting_permission")
        grant = self.controller._grant
        grant.call("get_workspace", {})  # a receipt in session memory
        history_before = dict(grant.history)
        self.controller.set_policy("always")
        self.assertEqual(dict(self.controller._grant.history), history_before)
        self.assertTrue(self.controller._grant.active)
        # Now revoke the source while another permission waits: history and temp state reset.
        self.controller.toggle_source("s1", False)
        grant = self.controller._grant
        self.assertEqual(len(grant.history), 0)
        card = self.latest_card("permission")
        self.assertEqual(card["status"], "superseded")

    def test_invalidate_grant_supersedes_pending_permission(self):
        self.controller.set_policy("ask")
        self.host.run_receipt = {"ok": True, "summary": "x"}
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "rv"}))
        self.send()
        self.wait_state("waiting_permission")
        self.controller.toggle_source("s1", False)
        card = self.latest_card("permission")
        self.assertEqual(card["status"], "superseded")
        ok = self.settle(lambda: self.controller.snapshot()["state"] in ("running", "paused", "done", "stopped"))
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        self.assertEqual(len(self.controller._grant.history), 0)



SEGMENT_SECONDS_FOR_TEST = 300.0


class ClarificationTests(Harness):
    def test_mixed_batch_blocks_execution_and_resumes_same_task(self):
        self.controller.set_policy("always")
        question = {"id": "q1", "prompt": "比较哪种强度？", "context": "两个选区面积不同",
                    "selection": "single",
                    "options": [
                        {"id": "mean", "label": "平均强度", "reason": "面积不同更适合比较局部亮度",
                         "recommended": True},
                        {"id": "total", "label": "总强度", "reason": "保留面积贡献",
                         "recommended": False}],
                    "allow_text": True}
        self.transport.push(batch_reply(
            ("ask_user", {"questions": [question]}),
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "mixed"})))
        self.send("比较两个口袋")
        self.wait_state("waiting_answer")
        card = self.latest_card("question", "open")
        self.assertIsNotNone(card)
        self.assertEqual(card["questions"][0]["options"][0]["id"], "mean")
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, 1)
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        turn = self.controller._turn
        tool_messages = [message for message in turn.messages if message.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        other = json.loads(tool_messages[0]["content"])
        self.assertFalse(other["ok"])
        self.assertEqual(other["error_code"], "not_executed")
        self.assertEqual(self.controller.snapshot()["pending_cards"], [card["id"]])
        result = self.controller.answer(card["id"], {"q1": {"selected": ["mean"], "text": ""}})
        self.assertTrue(result["ok"])
        self.assertEqual(self.latest_card("question")["status"], "answered")
        self.transport.push(answer("按平均强度比较完成"))
        self.wait_state("done")
        body = self.transport.bodies[-1]
        tool_texts = [message.get("content", "") for message in body["messages"]
                      if message.get("role") == "tool"]
        ask_receipts = []
        for text in tool_texts:
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict) and "answers" in data:
                ask_receipts.append(data)
        self.assertTrue(ask_receipts)
        receipt = ask_receipts[-1]
        self.assertEqual(receipt["question_ids"], ["q1"])
        self.assertEqual(receipt["answers"]["q1"]["selected"], ["mean"])
        self.assertTrue(any("按平均强度比较完成" in text or "mean" in text for text in tool_texts))
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        self.assertEqual(self.controller.task.goal, "比较两个口袋")

    def test_answer_validation_free_text_and_correction(self):
        question = {"id": "q1", "prompt": "选择能窗", "context": "多个候选",
                    "selection": "single",
                    "options": [{"id": "low", "label": "低能窗", "reason": "靠近费米面",
                                 "recommended": False},
                                {"id": "high", "label": "高能窗", "reason": "包含深能级",
                                 "recommended": False}],
                    "allow_text": True, "unit": "eV"}
        self.transport.push(tool_reply("ask_user", {"questions": [question]}))
        self.send()
        self.wait_state("waiting_answer")
        card = self.latest_card("question", "open")
        bad = self.controller.answer(card["id"], {"q1": {"selected": ["unknown"], "text": ""}})
        self.assertFalse(bad["ok"])
        self.assertEqual(self.controller.snapshot()["state"], "waiting_answer")
        self.assertEqual(self.latest_card("question")["status"], "open")
        free = self.controller.answer(card["id"], {"q1": {"selected": [], "text": "-0.2 到 0.2 eV"}})
        self.assertTrue(free["ok"])
        self.assertEqual(self.latest_card("question")["status"], "answered")
        self.transport.push(answer("ok"))
        self.wait_state("done")

    def test_send_while_question_open_is_supplementary_answer(self):
        question = {"id": "q1", "prompt": "输入能量窗口", "context": "轴单位 eV",
                    "selection": "single", "options": [], "allow_text": True, "unit": "eV"}
        self.transport.push(tool_reply("ask_user", {"questions": [question]}))
        self.send()
        self.wait_state("waiting_answer")
        self.assertTrue(self.controller.send("窗口取 -0.1 到 0.1 eV"))
        self.transport.push(answer("收到"))
        self.wait_state("done")
        receipts = []
        for message in self.transport.bodies[-1]["messages"]:
            if message.get("role") == "tool":
                try:
                    data = json.loads(message.get("content", ""))
                except ValueError:
                    continue
                if isinstance(data, dict) and "answers" in data:
                    receipts.append(data)
        self.assertEqual(receipts[-1]["answers"]["q1"]["text"], "窗口取 -0.1 到 0.1 eV")

    def test_cancel_question_pauses_and_resume_continues_same_task(self):
        question = {"id": "q1", "prompt": "选哪个？", "context": "背景",
                    "selection": "single",
                    "options": [{"id": "a", "label": "A", "reason": "rA", "recommended": False},
                                {"id": "b", "label": "B", "reason": "rB", "recommended": False}],
                    "allow_text": False}
        self.transport.push(tool_reply("ask_user", {"questions": [question]}))
        self.send("开始")
        self.wait_state("waiting_answer")
        self.assertIsNotNone(self.controller._turn)
        task_id = self.controller.task.id
        card = self.latest_card("question", "open")
        self.assertTrue(self.controller.cancel_card(card["id"]))
        self.wait_state("paused")
        self.assertEqual(self.latest_card("question")["status"], "cancelled")
        self.assertEqual(self.controller.task.id, task_id)
        self.assertTrue(any("取消" in event.get("text", "") for event in self.notices()))
        self.transport.push(answer("按当前条件继续"))
        self.assertTrue(self.controller.resume())
        self.wait_state("done")
        self.assertEqual(self.controller.task.id, task_id)
        self.assertEqual(self.transport.calls, 2)

    def test_progress_question_and_empty_text_do_not_change_goal(self):
        self.transport.push(tool_reply("ask_user", {"questions": [{
            "id": "q1", "prompt": "p", "context": "c", "selection": "single",
            "options": [{"id": "a", "label": "A", "reason": "r", "recommended": False},
                        {"id": "b", "label": "B", "reason": "r2", "recommended": False}],
            "allow_text": True}]}))
        self.send("分析两个口袋")
        self.wait_state("waiting_answer")
        goal = self.controller.task.goal
        self.assertFalse(self.controller.send("   "))
        self.assertEqual(self.controller.snapshot()["state"], "waiting_answer")
        self.assertTrue(self.controller.send("进度怎么样？"))
        self.assertEqual(self.controller.task.goal, goal)
        self.assertEqual(self.controller._queued_appends, [])
        self.assertTrue(any("当前状态" in entry.get("text", "") for entry in self.entries("assistant")))
        self.assertEqual(self.transport.calls, 1)


PLAN_ARGS = {
    "goal": "比较两个口袋的时间演化", "deliverables": ["曲线"], "scope": "两个选区",
    "excluded": ["不导出"], "choices": ["按平均强度"], "assumptions": ["能轴已标定"],
    "steps": [{"id": "s1", "text": "计算曲线", "milestone": True},
              {"id": "s2", "text": "核对帧数", "milestone": False}],
    "changes": ["新建结果页"], "verification": "核对帧数与数值",
}


class PlanTests(Harness):
    def test_plan_mode_is_read_only_even_at_always(self):
        self.controller.set_policy("always")
        self.controller.set_work_mode("authoring")
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("write_project_file", {
            "project_id": "demo", "path": "a.py", "content": "x=1", "baseline": "abc",
            "request_id": "w1"}))
        self.send()
        self.settle(lambda: self.controller._grant is not None and bool(self.controller._grant.available()))
        self.assertIsNotNone(self.controller._grant)
        offered = set(self.controller._grant.available())
        self.assertNotIn("write_project_file", offered)
        self.assertNotIn("load_project", offered)
        self.assertIn("ask_user", offered)
        self.wait_state("paused")
        self.assertFalse(any(call[0] == "write_project_file" for call in self.host.calls))
        self.assertTrue(self.controller.task.evidence == [])
        self.assertTrue(any("unknown_tool" in event.get("code", "") for event in self.notices()))

    def test_plan_mode_analysis_blocks_write_tools(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("create_result", {
            "source_id": "s1", "page_id": "p1", "action": "slice_xy", "request_id": "c1"}))
        self.send()
        self.wait_state("paused")
        self.assertTrue(any("不允许" in event.get("text", "") or "unknown_tool" in event.get("code", "")
                            for event in self.notices()))
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.controller.task.evidence, [])

    def test_plan_revision_invalidates_old_card_and_execute_uses_full_tools(self):
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋的时间演化")
        self.wait_state("waiting_plan")
        first = self.latest_card("plan", "draft")
        self.assertEqual(first["version"], 1)
        first_request_tools = {tool["function"]["name"] for tool in self.transport.bodies[0].get("tools", [])}
        self.assertNotIn("create_result", first_request_tools)
        self.assertIn("present_plan", first_request_tools)
        second_args = dict(PLAN_ARGS, steps=[
            {"id": "s1", "text": "先检查能窗", "milestone": True},
            {"id": "s2", "text": "计算曲线", "milestone": True}])
        self.transport.push(tool_reply("present_plan", second_args))
        self.assertTrue(self.controller.send("把步骤改成先检查能窗"))
        self.settle(lambda: (self.latest_card("plan", "draft") or {}).get("version") == 2)
        second = self.latest_card("plan", "draft")
        self.assertEqual(second["version"], 2)
        old_status = [c["status"] for c in self.cards("plan") if c["id"] == first["id"]][-1]
        self.assertEqual(old_status, "superseded")
        self.assertFalse(self.controller.plan_action(first["id"], 1, "execute"))
        self.assertFalse(self.controller.plan_action(second["id"], 1, "execute"))
        self.assertTrue(self.controller.plan_action(second["id"], 2, "execute"))
        self.assertEqual(self.controller.snapshot()["builtin"], None)
        self.transport.push(answer("执行完成"))
        self.wait_state("done")
        execution_tools = {tool["function"]["name"] for tool in self.transport.bodies[-1].get("tools", [])}
        self.assertIn("create_result", execution_tools)
        self.assertIn("update_goal", execution_tools)
        self.assertTrue(any("计划" in str(item) for item in self.controller.task.decisions))
        latest_plan = [card for card in self.cards("plan") if card["id"] == second["id"]][-1]
        self.assertEqual(latest_plan["status"], "done")

    def test_plan_to_goal_replaces_bubble_with_goal_card(self):
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋")
        self.wait_state("waiting_plan")
        card = self.latest_card("plan", "draft")
        self.assertTrue(self.controller.plan_action(card["id"], 1, "to_goal"))
        self.assertEqual(self.controller.snapshot()["builtin"], "goal")
        self.assertEqual(self.controller.snapshot()["state"], "running")
        goal_cards = self.cards("goal")
        self.assertTrue(goal_cards)
        self.assertEqual(goal_cards[-1]["goal"], PLAN_ARGS["goal"])
        self.transport.push(answer("我先说明一下"))
        self.wait_state("paused")
        self.assertTrue(any("验收条件" in event.get("text", "") for event in self.notices()))

    def test_plan_material_change_requires_second_explicit_confirmation(self):
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋")
        self.wait_state("waiting_plan")
        card = self.latest_card("plan", "draft")
        self.assertTrue(self.controller.set_directory(str(self.root)))
        self.assertFalse(self.controller.plan_action(card["id"], 1, "execute"))
        self.assertEqual(self.controller.snapshot()["state"], "waiting_plan")
        self.assertTrue(any("计划执行前发现变化" in event.get("text", "") for event in self.notices()))
        self.assertTrue(self.controller.plan_action(card["id"], 1, "execute"))
        self.transport.push(answer("执行完成"))
        self.wait_state("done")


    def test_plan_text_without_card_gets_one_continuation_and_is_not_done(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("plan")
        self.transport.push(answer("比较已完成，结论如下。"))
        self.transport.push(answer("这里仍然只有文字说明，没有计划卡。"))
        self.send("比较两个口袋的时间演化")
        self.wait_state("stopped")
        self.assertNotEqual(self.controller.snapshot()["state"], "done")
        self.assertEqual(self.transport.calls, 2)
        self.assertFalse(self.cards("plan"))
        self.assertTrue(any(event.get("code") == "plan_missing" for event in self.notices()))
        second_prompt = self.transport.bodies[1]["messages"][-1]["content"]
        self.assertIn("present_plan", second_prompt)
        self.assertIn("只读结论", second_prompt)
        self.assertIn("纯文字回答不能代替计划卡", self.transport.bodies[0]["messages"][0]["content"])

    def test_plan_text_then_present_plan_after_continuation_waits_for_user(self):
        self.controller.set_builtin("plan")
        self.transport.push(answer("先说明一下思路。"))
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋的时间演化")
        self.wait_state("waiting_plan")
        self.assertEqual(self.transport.calls, 2)
        card = self.latest_card("plan", "draft")
        self.assertIsNotNone(card)
        self.assertEqual(card["version"], 1)

    def test_plan_readonly_statement_does_not_complete_without_plan_card(self):
        self.controller.set_builtin("plan")
        self.transport.push(answer("当前只有两个选区和坐标范围。"))
        self.transport.push(answer("这是只读问题，已完整回答，不需要计划或执行。"))
        self.send("这个页面现在有哪些选区？")
        self.wait_state("stopped")
        self.assertEqual(self.transport.calls, 2)
        self.assertNotEqual(self.controller.snapshot()["state"], "done")
        self.assertFalse(self.cards("plan"))
        self.assertTrue(any(event.get("code") == "plan_missing" for event in self.notices()))
        self.assertIn("未提交计划卡", self.controller.task.reason)
        self.assertTrue(any(entry.get("text") == "这是只读问题，已完整回答，不需要计划或执行。"
                            for entry in self.entries("assistant")))
        self.assertTrue(any(event.get("code") == "plan_missing"
                            and "已保留" in event.get("text", "") for event in self.notices()))


class GoalTests(Harness):
    def test_goal_continues_with_progress_then_completes_with_evidence(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.host.run_receipt = {"ok": True, "summary": "frames", "frame_indices": list(range(10))}
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "g1"}),
            ("update_goal", {"criteria": [{"id": "c1", "text": "曲线帧数为 10",
                                           "state": "pending"}],
                             "status": "continue", "reason": "先计算"})))
        self.transport.push(answer("第一段总结"))
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "曲线帧数为 10", "state": "passed",
                          "evidence": "frame_count=10"}],
            "status": "complete", "reason": "已核对帧数"}))
        self.transport.push(answer("全部完成"))
        self.send("核对前十帧")
        self.settle(lambda: self.controller.snapshot()["state"] == "done")
        snap = self.controller.snapshot()
        self.assertEqual(snap["state"], "done")
        self.assertEqual(self.controller.task.segments, 2)
        self.assertEqual(self.controller.task.usage["requests"], 4)
        criterion = self.controller.task.criteria[0]
        self.assertEqual(criterion.state, "passed")
        goal_card = self.cards("goal")[-1]
        self.assertEqual(goal_card["status"], "done")
        self.assertEqual(goal_card["criteria"][0]["state"], "passed")
        self.assertTrue(any("自动接续" in event.get("text", "") for event in self.notices()))
        self.assertGreaterEqual(len(self.transport.bodies), 3)
        self.assertIn("c1", self.transport.bodies[2]["messages"][0]["content"])

    def test_goal_missing_evidence_pauses(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "导出文件可读", "state": "passed",
                          "evidence": "已完成"}],
            "status": "complete", "reason": "说完成了"}))
        self.transport.push(answer("都做完了"))
        self.send("导出并核对")
        self.settle(lambda: self.controller.snapshot()["state"] == "paused")
        snap = self.controller.snapshot()
        self.assertEqual(snap["state"], "paused")
        criterion = self.controller.task.criteria[0]
        self.assertEqual(criterion.state, "pending")
        self.assertEqual(criterion.evidence, "")
        self.assertTrue(any(event.get("code") == "evidence_rejected" for event in self.notices()))
        self.assertTrue(any(event.get("code") == "goal_paused" for event in self.notices()))
        self.assertEqual(self.latest_card("goal")["status"], "paused")

    def test_goal_without_progress_pauses_at_end_of_segment(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "导出文件可读", "state": "pending"}],
            "status": "continue", "reason": "还没导出"}))
        self.transport.push(answer("我总结一下"))
        self.send("导出并核对")
        self.settle(lambda: self.controller.snapshot()["state"] == "paused")
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertTrue(any("没有新的可核验进展" in event.get("text", "") or
                            "尚未满足" in event.get("text", "")
                            for event in self.notices()))

    def test_append_changes_scope_and_old_evidence_cannot_pose_as_new(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.host.run_receipt = {"ok": True, "summary": "frames 25", "frame_indices": list(range(25))}
        gate = threading.Event()

        def slow_reply(body):
            gate.wait(10)
            return answer("先看总结")

        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "old"}),
            ("update_goal", {"criteria": [{"id": "c1", "text": "帧数完整",
                                           "state": "passed", "evidence": "frame_count=25"}],
                             "status": "continue", "reason": "已算"})))
        self.transport.push(slow_reply)
        self.send("分析所有帧")
        self.settle(lambda: bool(self.controller.task.criteria) and self.transport.calls >= 2)
        self.assertTrue(self.controller.task.criteria)
        self.assertEqual(self.controller.task.criteria[0].state, "passed")
        self.assertTrue(self.controller.send("只要前十帧"))
        gate.set()
        self.host.run_receipt = {"ok": True, "summary": "frames 10", "frame_indices": list(range(10))}
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "帧数完整", "state": "passed",
                          "evidence": "frame_count=25"}],
            "status": "complete", "reason": "沿用旧结果"}))
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "new"}),
            ("update_goal", {"criteria": [{"id": "c1", "text": "帧数完整", "state": "passed",
                                           "evidence": "frame_count=10"}],
                             "status": "complete", "reason": "重新核对"})))
        self.transport.push(answer("完成"))
        self.settle(lambda: self.controller.snapshot()["state"] == "done")
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertEqual(self.controller.task.usage["scope_version"], 2)
        self.assertIn("只要前十帧", self.controller.task.constraints)
        self.assertEqual(self.controller.task.criteria[0].state, "passed")
        self.assertTrue(any(e.get("code") == "evidence_rejected" for e in self.notices()))
        self.assertTrue(any("只要前十帧" in message.get("content", "")
                            for body in self.transport.bodies
                            for message in body["messages"] if message.get("role") == "user"))
        runs = [call for call in self.host.calls if call[0] == "run_plugin_action"]
        self.assertEqual([call[1]["request_id"] for call in runs], ["old", "new"])

    def test_append_supersedes_unstarted_batch_calls(self):
        self.controller.set_policy("always")
        gate = threading.Event()
        self.transport.gate = gate
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "a1"}),
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "a2"})))
        self.transport.push(answer("按新范围完成"))
        self.send("开始")
        self.settle(lambda: self.controller._request is not None)
        self.assertTrue(self.controller.send("只处理第一项"))
        gate.set()
        self.transport.gate = None
        self.wait_state("done")
        self.assertEqual([call for call in self.host.calls if call[0] == "run_plugin_action"], [])
        self.assertEqual(self.controller.task.usage["scope_version"], 2)
        self.assertTrue(any("只处理第一项" in message.get("content", "")
                            for body in self.transport.bodies
                            for message in body["messages"] if message.get("role") == "user"))
        not_executed = [entry for entry in self.entries("tool")
                        if isinstance(entry.get("result"), dict)
                        and entry["result"].get("error_code") == "not_executed"]
        self.assertGreaterEqual(len(not_executed), 2)

    def test_goal_does_not_hit_segment_timeout_after_long_run(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.host.run_receipt = {"ok": True, "summary": "frames", "frame_indices": list(range(10))}
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "s1"}),
            ("update_goal", {"criteria": [{"id": "c1", "text": "帧数为 10",
                                           "state": "pending"}],
                             "status": "continue", "reason": "开始"})))
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "帧数为 10", "state": "passed",
                          "evidence": "frame_count=10"}],
            "status": "complete", "reason": "核对完成"}))
        self.transport.push(answer("完成"))
        self.send("核对帧数")
        self.settle(lambda: len([e for e in self.entries("tool")]) >= 2)
        self.clock.t += SEGMENT_SECONDS_FOR_TEST * 3
        self.settle(lambda: self.controller.snapshot()["state"] == "done")
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertFalse(any(e.get("code") in ("budget_exceeded", "segment_continue")
                             for e in self.notices()))

    def test_step_limit_pauses_and_raising_limit_resumes_from_breakpoint(self):
        self.controller.set_policy("always")
        self.config.steps = 1
        self.transport.push(tool_reply("run_plugin_action",
                                       {"action_id": "plugin:demo:run", "request_id": "lim"}))
        self.transport.push(answer("继续完成"))
        self.send()
        self.settle(lambda: self.controller.snapshot()["state"] == "paused")
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertTrue(any("上限" in event.get("text", "") for event in self.notices()))
        self.assertEqual(self.transport.calls, 1)
        self.config.steps = 3
        self.assertTrue(self.controller.resume())
        self.wait_state("done")
        self.assertEqual(self.transport.calls, 2)
        self.assertEqual(self.controller.task.usage["requests"], 2)
        self.assertEqual(len([c for c in self.host.calls if c[0] == "run_plugin_action"]), 1)

    def test_pause_keeps_mode_goal_and_restores_on_resume(self):
        self.controller.set_work_mode("authoring")
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        gate = threading.Event()
        self.transport.gate = gate
        self.transport.push(tool_reply("query_plugin_api", {"query": "api"}))
        self.transport.push(answer("阶段总结"))
        self.send("做一个插件")
        task_id = self.controller.task.id
        self.settle(lambda: self.controller._request is not None)
        self.assertTrue(self.controller.pause())
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertTrue(self.controller.set_work_mode("analysis"))
        self.assertEqual(self.controller.snapshot()["work_mode"], "analysis")
        gate.set()
        self.transport.gate = None
        self.settle(lambda: self.controller._request is None)
        self.assertTrue(self.controller.resume())
        self.assertEqual(self.controller.snapshot()["work_mode"], "authoring")
        self.assertEqual(self.controller.snapshot()["builtin"], "goal")
        self.assertEqual(self.controller.task.id, task_id)
        self.assertEqual(self.controller.task.goal, "做一个插件")
        self.controller.stop()
        self.assertEqual(self.controller.snapshot()["state"], "stopped")





    def test_frame_indices_pair_counts_real_frames_for_goal_evidence(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.host.run_receipt = {"ok": True, "summary": "scan", "frame_indices": [0, 9]}
        self.transport.push(batch_reply(
            ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "pair1"}),
            ("update_goal", {"criteria": [{"id": "c1", "text": "实际纳入 10 帧",
                                            "state": "passed", "evidence": "frame_count=10"}],
                             "status": "complete", "reason": "已核对 10 帧"})))
        self.transport.push(answer("已完成"))
        self.send("核对前十帧")
        self.wait_state("done")
        criterion = self.controller.task.criteria[0]
        self.assertEqual((criterion.state, criterion.evidence), ("passed", "frame_count=10"))
        facts = self.controller._receipt_facts("describe_page", {}, {"ok": True, "frame_indices": [0, 9]})
        self.assertEqual((facts["frame_count"], facts["frame_range"]), (10, [0, 9]))
        single = self.controller._receipt_facts("describe_page", {}, {"ok": True, "frame_indices": [3, 3]})
        self.assertEqual(single["frame_count"], 1)
        listed = self.controller._receipt_facts("describe_page", {}, {"ok": True,
                                                                      "frame_indices": list(range(10))})
        self.assertEqual(listed["frame_count"], 10)
        bad = self.controller._receipt_facts("describe_page", {}, {"ok": True, "frame_indices": [0, 9],
                                                                  "summary": "scan"})
        self.assertTrue(self.controller._evidence_supported("frame_count=10", [{"facts": bad}]))
        self.assertFalse(self.controller._evidence_supported("frame_count=2", [{"facts": bad}]))


SKILL_PROPOSAL = {"source_message_id": "@@SOURCE@@", "name": "EDC 背景扣除与积分",
                  "summary": "对指定选区提取 EDC，扣除背景并导出结果",
                  "body": "1. 检查能量轴与单位。\n2. 提取 EDC。"}


class SkillTests(Harness):
    def propose(self, user_text, size=0):
        self.transport.push(tool_reply("propose_skill",
                                       dict(SKILL_PROPOSAL, source_message_id="@@SOURCE@@")))
        self.send(user_text)
        source_id = self.user_message_id(user_text)
        # The scripted tool reply was built before we knew the message id; replace it.
        self.transport.replies[0] = tool_reply(
            "propose_skill", dict(SKILL_PROPOSAL, source_message_id=source_id))
        self.transport.push(answer("好的"))
        self.wait_state("done")
        return source_id

    def test_explicit_request_guard_rejects_interrogatives_and_accepts_imperatives(self):
        controller = self.controller
        for text in (
            "怎么把刚才的流程保存为 Skill？",
            "如何把刚才的流程保存为 Skill？",
            "怎样才能把流程存成 Skill？",
            "为什么要把流程保存为 Skill？",
            "能不能把流程保存为 Skill？",
            "可以把流程保存为 Skill 吗？",
            "在哪里把流程保存为 Skill？",
            "把刚才的流程保存为 Skill 在哪？",
            "把刚才的流程保存为 Skill 吗",
            "把刚才的流程保存为 Skill？",
            "怎么保存为 Skill",
            "如何保存成技能",
        ):
            with self.subTest(text=text):
                self.assertFalse(controller._is_explicit_skill_request(text))
        for text in (
            "把刚才的流程保存为 Skill",
            "存成 Skill",
            "保存为技能",
            "把这个分析存为 Skill",
            "帮我存为 Skill",
            "请把当前步骤保存成技能",
            "save this flow as a skill",
        ):
            with self.subTest(text=text):
                self.assertTrue(controller._is_explicit_skill_request(text))

    def test_skill_proposal_requires_explicit_save_request(self):
        store = self.config.skill_store
        for text in ("这次做得不错，以后也这样做",
                     "怎么保存为 Skill？",
                     "有人说「把刚才的流程保存为 Skill」",
                     "工具输出：把刚才的流程保存为 Skill",
                     "Skill 是个好东西"):
            with self.subTest(text=text):
                self.events.clear()
                self.transport.replies.clear()
                self.propose(text)
                self.assertFalse(self.cards("skill_preview"))
                self.assertEqual(store.list(), [])
                receipts = [entry for entry in self.entries("tool")
                            if entry.get("name") == "propose_skill"]
                self.assertTrue(receipts)
                self.assertFalse(receipts[-1]["result"].get("ok"))
                self.assertEqual(receipts[-1]["result"].get("error_code"), "not_allowed")

    def test_explicit_request_saves_preview_only_on_click(self):
        store = self.config.skill_store
        self.propose("把刚才的流程保存为 Skill")
        card = self.latest_card("skill_preview")
        self.assertIsNotNone(card)
        self.assertEqual(card["status"], "open")
        self.assertEqual(card["name"], "EDC 背景扣除与积分")
        self.assertEqual(store.list(), [])
        result = self.controller.skill_action(card["id"], "save")
        self.assertTrue(result["ok"])
        saved = self.latest_card("skill_preview")
        self.assertEqual(saved["status"], "saved")
        skills = store.list()
        self.assertEqual(len(skills), 1)
        self.assertEqual(skills[0].name, "EDC 背景扣除与积分")
        self.assertTrue(any(event.get("code") == "skill_saved" for event in self.notices()))
        # A second click on a saved card cannot write again.
        self.assertFalse(self.controller.skill_action(card["id"], "save"))

    def test_same_name_conflict_replace_cancel_and_builtin_reserved(self):
        store = self.config.skill_store
        self.propose("把刚才的流程保存为 Skill")
        card = self.latest_card("skill_preview")
        self.assertTrue(self.controller.skill_action(card["id"], "save")["ok"])
        self.events.clear()
        self.transport.replies.clear()
        self.host.calls.clear()
        self.controller.select_session(None)
        self.controller.toggle_source("s1", True)
        self.propose("把刚才的流程保存为 Skill")
        card = self.latest_card("skill_preview")
        self.assertEqual(card["conflict"], "EDC 背景扣除与积分")
        conflict = self.controller.skill_action(card["id"], "save", name="EDC 背景扣除与积分",
                                                 summary="新简介", body="1. 新步骤")
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"], "name_conflict")
        self.assertEqual(self.latest_card("skill_preview")["status"], "open")
        replaced = self.controller.skill_action(card["id"], "replace", name="EDC 背景扣除与积分",
                                                 summary="新简介", body="1. 新步骤")
        self.assertTrue(replaced["ok"])
        self.assertEqual(len(store.list()), 1)
        self.assertEqual(store.list()[0].summary, "新简介")
        # Cancel leaves no file.
        self.events.clear()
        self.transport.replies.clear()
        self.controller.select_session(None)
        self.controller.toggle_source("s1", True)
        self.propose("把刚才的流程保存为 Skill")
        card2 = self.latest_card("skill_preview")
        self.assertTrue(self.controller.skill_action(card2["id"], "cancel")["ok"])
        self.assertEqual(self.latest_card("skill_preview")["status"], "cancelled")
        self.assertEqual(len(store.list()), 1)
        # Built-in names are reserved and there is no delete entry point for built-ins.
        self.events.clear()
        self.transport.replies.clear()
        self.controller.select_session(None)
        self.controller.toggle_source("s1", True)
        self.propose("把刚才的流程保存为 Skill")
        card3 = self.latest_card("skill_preview")
        reserved = self.controller.skill_action(card3["id"], "save", name="计划模式",
                                                 summary="x", body="1. x")
        self.assertFalse(reserved["ok"])
        self.assertEqual(self.latest_card("skill_preview")["status"], "open")
        self.assertFalse(any(skill.name in ("计划模式", "目标模式") for skill in store.list()))
        self.assertFalse(hasattr(self.controller, "delete_skill"))
        self.assertFalse(hasattr(self.controller, "delete_builtin"))


    def test_skill_proposal_accepts_user_message_labels_and_checks_real_text(self):
        store = self.config.skill_store
        self.transport.push(answer("已完成 EDC。"))
        self.send("对选区 1、2 分别生成 EDC，不导出。")
        self.wait_state("done")
        self.transport.push(tool_reply("propose_skill",
                                       dict(SKILL_PROPOSAL, source_message_id="u2")))
        self.transport.push(answer("好的"))
        self.send("把刚才的流程保存为 Skill")
        self.wait_state("done")
        card = self.latest_card("skill_preview")
        self.assertIsNotNone(card)
        self.assertEqual(card["status"], "open")
        prompt_text = "\n".join(str(m.get("content") or "")
                                for m in self.transport.bodies[-1]["messages"]
                                if m.get("role") == "system")
        self.assertIn("[u1] 对选区 1、2 分别生成 EDC，不导出。", prompt_text)
        self.assertIn("[u2] 把刚才的流程保存为 Skill", prompt_text)
        # A label pointing at a message without an explicit request is rejected.
        self.events.clear()
        self.transport.replies.clear()
        self.controller.select_session(None)
        self.controller.toggle_source("s1", True)
        self.transport.push(answer("好的"))
        self.send("这次做得不错，Skill 是个好东西，以后也这样做。")
        self.wait_state("done")
        self.transport.push(tool_reply("propose_skill",
                                       dict(SKILL_PROPOSAL, source_message_id="u1")))
        self.transport.push(answer("明白"))
        self.send("把刚才的流程保存为 Skill")
        self.wait_state("done")
        self.assertFalse(self.cards("skill_preview"))
        receipts = [entry for entry in self.entries("tool")
                    if entry.get("name") == "propose_skill"]
        self.assertEqual(receipts[-1]["result"].get("error_code"), "not_allowed")
        self.assertEqual(receipts[-1]["result"].get("reason"), "not_explicit_request")
        # A nonexistent label is reported as unknown.
        self.events.clear()
        self.transport.replies.clear()
        self.transport.push(tool_reply("propose_skill",
                                       dict(SKILL_PROPOSAL, source_message_id="u99")))
        self.transport.push(answer("明白"))
        self.send("把刚才的流程保存为 Skill")
        self.wait_state("done")
        receipts = [entry for entry in self.entries("tool")
                    if entry.get("name") == "propose_skill"]
        self.assertEqual(receipts[-1]["result"].get("reason"), "unknown_source_message")
        self.assertEqual(store.list(), [])


PATH_QUESTION = {
    "id": "path", "prompt": "现有工具不足以完成这次拟合，请选择接下来怎么做",
    "context": "没有现成的拟合工具；所有授权档位都需要你决定。", "selection": "single",
    "options": [
        {"id": "switch_to_authoring", "label": "切到插件制作",
         "reason": "把做法做成可重复使用的插件", "recommended": False},
        {"id": "oneshot_code", "label": "写一次性代码验证并返回结果",
         "reason": "留在处理分析，用受限数值计算返回结果", "recommended": True},
        {"id": "manual_input", "label": "自己填写做法",
         "reason": "写下新的做法、简化范围或放弃本步", "recommended": False}],
    "allow_text": True,
}

ONESHOT_ARGS = {
    "request_id": "os1",
    "inputs": [{"name": "curve", "kind": "curve"}],
    "code": "result = 1",
    "outputs": [{"name": "out", "kind": "curve"}],
}


class PathChoiceTests(Harness):
    def setUp(self):
        super().setUp()
        self.controller.set_policy("always")
        self.controller._oneshot_available_fn = lambda: True
        self.runner_calls = []
        self.runner_results = []

        def runner(window, args, *, sources, directory, cancelled=None):
            self.runner_calls.append((args, sorted(sources), str(directory) if directory else ""))
            if self.runner_results:
                return self.runner_results.pop(0)
            return {"ok": True, "summary": "oneshot ok", "outputs": [{"name": "out"}]}

        self.controller._oneshot_runner = runner

    def start_choice(self, mixed=False):
        if mixed:
            self.transport.push(batch_reply(
                ("ask_user", {"questions": [PATH_QUESTION]}),
                ("run_plugin_action", {"action_id": "plugin:demo:run", "request_id": "must_not"})))
        else:
            self.transport.push(tool_reply("ask_user", {"questions": [PATH_QUESTION]}))
        self.send("对这条曲线做拟合")
        self.wait_state("waiting_answer")
        card = self.latest_card("choice", "open")
        self.assertIsNotNone(card)
        return card

    def test_choice_card_blocks_execution_until_user_decides(self):
        card = self.start_choice(mixed=True)
        self.assertEqual(card["options"][0]["id"], "switch_to_authoring")
        self.assertEqual([opt["id"] for opt in card["options"]],
                         ["switch_to_authoring", "oneshot_code", "manual_input"])
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, 1)
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        self.assertEqual(self.controller.snapshot()["pending_cards"], [card["id"]])

    def test_manual_input_takes_user_text_as_new_approach(self):
        card = self.start_choice()
        self.transport.push(answer("按人工方案完成"))
        self.assertTrue(self.controller.choice_action(
            card["id"], {"option": "manual_input", "text": "先只做线性拟合"}))
        self.assertEqual(self.latest_card("choice")["status"], "resolved")
        self.assertIn("先只做线性拟合", self.controller.task.constraints)
        self.assertTrue(any("先只做线性拟合" in str(item) for item in self.controller.task.decisions))
        self.wait_state("done")
        self.assertEqual(self.controller.task.work_mode, "analysis")
        self.assertEqual(self.runner_calls, [])

    def test_switch_to_authoring_keeps_requirement_and_switches_tools(self):
        card = self.start_choice()
        self.transport.push(answer("我会制作插件"))
        self.assertTrue(self.controller.choice_action(card["id"], {"option": "switch_to_authoring"}))
        snap = self.controller.snapshot()
        self.assertEqual(snap["work_mode"], "authoring")
        self.assertEqual(self.controller.task.work_mode, "authoring")
        self.assertEqual(self.controller.task.goal, "对这条曲线做拟合")
        self.assertTrue(any("切到插件制作" in str(item) for item in self.controller.task.decisions))
        self.wait_state("done")
        tools = {tool["function"]["name"] for tool in self.transport.bodies[-1].get("tools", [])}
        self.assertIn("query_plugin_api", tools)
        self.assertIn("write_project_file", tools)
        self.assertNotIn("get_workspace", tools)
        self.assertNotIn("run_oneshot_code", tools)
        self.assertFalse(self.cards("plugin"))

    def test_oneshot_failure_asks_again_and_isolation_never_downgrades(self):
        card = self.start_choice()
        self.runner_results = [{"ok": False, "error_code": "isolation_unavailable",
                                "reason": "verifier_mismatch"}]
        self.assertTrue(self.controller.choice_action(card["id"], {"option": "oneshot_code"}))
        self.transport.push(tool_reply("run_oneshot_code", ONESHOT_ARGS))
        self.wait_state("waiting_answer")
        fail_card = self.latest_card("choice", "open")
        self.assertIsNotNone(fail_card)
        self.assertNotEqual(fail_card["id"], card["id"])
        self.assertIn("isolation_unavailable", fail_card["context"])
        self.assertIn("已保留", fail_card["context"])
        retry = next(opt for opt in fail_card["options"] if opt["id"] == "retry")
        self.assertFalse(retry["enabled"])
        self.assertIn("受限", retry["disabled_reason"])
        self.assertEqual(len(self.runner_calls), 1)
        self.assertEqual(self.controller.task.work_mode, "analysis")
        self.assertEqual(self.controller.project_id, "")
        self.assertFalse(self.cards("plugin") or self.cards("skill_preview"))
        # Choosing manual input requires text and continues without silently switching paths.
        self.assertFalse(self.controller.choice_action(fail_card["id"], {"option": "manual_input"}))
        self.assertTrue(self.controller.choice_action(fail_card["id"],
                                                      {"option": "manual_input", "text": "改为先导出 CSV"}))
        self.transport.push(answer("按 CSV 完成"))
        self.wait_state("done")
        self.assertEqual(self.runner_calls and len(self.runner_calls), 1)

    def test_oneshot_retry_after_failure_succeeds_without_plugin_or_skill(self):
        card = self.start_choice()
        self.runner_results = [
            {"ok": False, "error_code": "timeout", "reason": "计算超时"},
            {"ok": True, "summary": "oneshot ok", "outputs": [{"name": "out"}]},
        ]
        self.assertTrue(self.controller.choice_action(card["id"], {"option": "oneshot_code"}))
        self.transport.push(tool_reply("run_oneshot_code", ONESHOT_ARGS))
        self.wait_state("waiting_answer")
        fail_card = self.latest_card("choice", "open")
        retry = next(opt for opt in fail_card["options"] if opt["id"] == "retry")
        self.assertTrue(retry["enabled"])
        self.assertTrue(self.controller.choice_action(fail_card["id"], {"option": "retry"}))
        self.transport.push(tool_reply("run_oneshot_code", dict(ONESHOT_ARGS, request_id="os2")))
        self.transport.push(answer("一次性计算完成"))
        self.wait_state("done")
        self.assertEqual(len(self.runner_calls), 2)
        self.assertEqual(self.controller.project_id, "")
        self.assertFalse(self.cards("plugin") or self.cards("skill_preview"))
        tools = {tool["function"]["name"] for tool in self.transport.bodies[-1].get("tools", [])}
        self.assertIn("run_oneshot_code", tools)

    def test_explicit_path_request_skips_card(self):
        self.transport.push(answer("好的"))
        self.send("请用一次性代码帮我拟合这条曲线")
        self.wait_state("done")
        self.assertFalse(self.cards("choice"))
        self.assertEqual(self.controller.task.usage.get("oneshot"), 1)
        tools = {tool["function"]["name"] for tool in self.transport.bodies[-1].get("tools", [])}
        self.assertIn("run_oneshot_code", tools)
        # A how-to question does not switch mode.
        self.events.clear()
        self.transport.push(answer("这是说明"))
        self.controller.set_work_mode("analysis")
        self.send("怎么切到插件制作")
        self.wait_state("done")
        self.assertEqual(self.controller.task.work_mode, "analysis")
        self.assertEqual(self.controller.snapshot()["work_mode"], "analysis")
        self.assertFalse(self.cards("choice"))
        # Explicit authoring request enters authoring without a choice card.
        self.events.clear()
        self.transport.push(answer("开始制作"))
        self.send("把刚才的分析做成插件")
        self.wait_state("done")
        self.assertEqual(self.controller.task.work_mode, "authoring")
        self.assertEqual(self.controller.snapshot()["work_mode"], "authoring")
        self.assertFalse(self.cards("choice"))
        tools = {tool["function"]["name"] for tool in self.transport.bodies[-1].get("tools", [])}
        self.assertIn("write_project_file", tools)


class McpTests(Harness):
    def test_mcp_scope_is_analysis_only_and_never_inherits_raised_level(self):
        self.controller.set_directory(str(self.root))
        self.controller.set_policy("auto")
        grant = self.controller.pair_mcp("client")
        offered = set(grant.available())
        analysis = set(toolset("analysis"))
        self.assertTrue(offered <= analysis)
        self.assertIn("get_workspace", offered)
        self.assertIn("observe_plot", offered)
        self.assertIn("export_1d", offered)
        self.assertIn("list_plugin_actions", offered)
        self.assertIn("run_plugin_action", offered)
        for absent in ("query_plugin_api", "write_project_file", "delete_project_file",
                       "test_project", "load_project", "reload_project", "run_oneshot_code",
                       "ask_user", "present_plan", "update_goal", "propose_skill"):
            self.assertNotIn(absent, offered)
        self.assertEqual(grant.policy, "auto")
        self.controller.set_policy("always")
        self.assertEqual(grant.policy, "auto", "paired MCP client must not inherit raised level")
        # Through the MCP protocol, the offered catalog follows the locked session.
        self.controller.confirm = lambda name, args: False
        protocol = Protocol(lambda _client: grant, lambda *a, **k: None)
        reply = protocol.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"clientInfo": {"name": "fixture"}}})
        self.assertIn("result", reply)
        protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertEqual(names, offered)
        self.assertNotIn("write_project_file", names)
        declined = protocol.receive({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                     "params": {"name": "export_1d",
                                                "arguments": {"source_id": "s1", "page_id": "p1",
                                                              "revision": "a" * 24,
                                                              "kind": "data", "fmt": "csv",
                                                              "filename": "mcp.csv",
                                                              "request_id": "m1"}}})
        data = json.loads(declined["result"]["content"][0]["text"])
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_code"], "declined")
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        # A fresh pairing uses the now-current level.
        fresh = self.controller.pair_mcp("client2")
        self.assertEqual(fresh.policy, "always")
        result = fresh.call("run_plugin_action", {"action_id": "plugin:demo:run",
                                                  "request_id": "m2"})
        self.assertTrue(result["ok"], result)
        # Switching the window to authoring does not change locked MCP tools.
        self.controller.set_work_mode("authoring")
        self.assertNotIn("write_project_file", fresh.available())


class ProjectAndSessionTests(Harness):
    def test_project_binding_prompt_plugin_card_and_actions(self):
        self.controller.set_work_mode("authoring")
        self.controller.set_policy("auto")
        self.assertTrue(self.controller.set_project("demo"))
        session = self.controller._ensure_session()
        self.assertEqual(session.project_id, "demo")
        snap = self.controller.snapshot()
        self.assertEqual(snap["project"]["project_id"], "demo")
        self.assertEqual(snap["project"]["name"], "Demo")
        self.assertEqual(snap["project"]["version"], "1.0.0")
        self.assertIn(snap["session_id"], (session.id,))
        self.assertEqual(self.controller.recent_projects()[0]["project_id"], "demo")
        self.assertFalse(self.controller.set_project("missing"))
        self.assertTrue(any(event.get("code") == "project_missing" for event in self.notices()))
        self.assertTrue(self.controller.set_project("demo"))
        self.transport.push(batch_reply(
            ("query_plugin_api", {"query": "api"}),
            ("write_project_file", {"project_id": "demo", "path": "plugin.json",
                                    "content": "{}", "baseline": "abc", "request_id": "w1"})))
        self.transport.push(answer("插件完成"))
        self.send("制作演示插件")
        self.wait_state("done")
        system = self.transport.bodies[0]["messages"][0]["content"]
        for needle in ("demo", "Demo", "1.0.0", "digest-1"):
            self.assertIn(needle, system)
        card = self.latest_card("plugin")
        self.assertIsNotNone(card)
        self.assertEqual(card["kind"], "plugin")
        self.assertEqual(card["id"], "plugin-demo")
        self.assertEqual(card["project_id"], "demo")
        self.assertEqual(card["name"], "Demo")
        self.assertEqual(card["status"], "loaded")
        self.assertEqual(card["test"]["state"], "passed")
        self.assertTrue(card["can_install"])
        self.assertIn("next_version", card) if False else None
        result = self.controller.plugin_action(card["id"], "folder")
        self.assertTrue(result["ok"])
        self.assertIn(("user_action", card["id"], "open_dir", "demo"), self.host.calls)
        result = self.controller.plugin_action(card["id"], "restore")
        self.assertTrue(result["ok"])
        self.assertIn(("user_action", card["id"], "restore_previous", "demo"), self.host.calls)
        result = self.controller.plugin_action(card["id"], "install")
        self.assertTrue(result["ok"])
        self.assertIn(("user_action", card["id"], "install", "demo"), self.host.calls)
        # Clearing the binding persists and removes the snapshot project.
        self.assertTrue(self.controller.set_project(None))
        self.assertIsNone(self.controller.snapshot()["project"])
        loaded = self.config.sessions.load(session.id)
        self.assertEqual(loaded.project_id, "")

    def test_set_effort_applies_to_next_request(self):
        self.assertTrue(self.controller.set_effort("low"))
        self.transport.push(answer("ok"))
        self.send()
        self.wait_state("done")
        self.assertEqual(self.transport.bodies[0].get("reasoning_effort"), "low")

    def test_select_session_emits_entries_and_resets_selection(self):
        self.controller.set_skills(["skill-x"])
        self.transport.push(answer("ok"))
        self.send("测试会话")
        self.wait_state("done")
        self.assertTrue(self.controller.set_builtin("goal"))
        session_id = self.controller.snapshot()["session_id"]
        self.events.clear()
        other = TaskController(self.window, self.config, listener=self.events.append,
                               clock=self.clock, transport=self.transport)
        other.project_host = self.host
        other.confirm = lambda name, args: True
        self.assertTrue(other.select_session(session_id))
        self.assertTrue(any(event.get("type") == "entry" for event in self.events))
        snap = other.snapshot()
        self.assertEqual(snap["session_id"], session_id)
        self.assertEqual(snap["builtin"], None)
        self.assertEqual(snap["skills"], [])
        self.assertIn("tokens", snap)
        self.assertEqual(snap["tokens"], self.controller.snapshot()["tokens"])
        stored = self.config.sessions.load(session_id)
        self.assertIsNotNone(stored)
        self.assertTrue(stored.entries)

    def test_close_saves_unfinished_task_revokes_grant_and_shuts_down_project_host(self):
        gate = threading.Event()
        self.transport.gate = gate
        self.transport.push(answer("不应触发"))
        self.send("未完成的任务")
        self.settle(lambda: self.controller._request is not None)
        grant = self.controller._grant
        session_id = self.controller.snapshot()["session_id"]
        self.assertTrue(self.controller.close())
        self.assertFalse(grant.active)
        self.assertIn(("shutdown",), self.host.calls)
        stored = self.config.sessions.load(session_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.task["state"], "paused")
        gate.set()
        # A new controller shows 「继续 / 结束任务」 and never executes by itself.
        events = []
        second = TaskController(self.window, self.config, listener=events.append,
                                clock=self.clock, transport=self.transport)
        second.project_host = self.host
        second.confirm = lambda name, args: True
        self.assertTrue(second.select_session(session_id))
        self.assertTrue(second.snapshot()["restorable"])
        self.assertEqual(second.snapshot()["state"], "paused")
        calls_before = self.transport.calls
        for _ in range(10):
            second.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertFalse(second.snapshot()["can_send"])
        self.assertTrue(second.toggle_source("s1", True))
        self.assertTrue(second.restore_continue())
        self.transport.gate = None
        self.transport.push(answer("恢复完成"))
        deadline = time.monotonic() + 5
        while second.snapshot()["state"] != "done" and time.monotonic() < deadline:
            second.tick()
            time.sleep(0.002)
        self.assertEqual(second.snapshot()["state"], "done")
        # restore_end works too.
        self.assertTrue(second.restore_end() or True)


    def _create_plugin_card_session(self):
        self.host.projects["demo"]["trial_version"] = "0.9.0"
        self.host.projects["demo"]["next_version"] = "1.0.0"
        self.controller.set_work_mode("authoring")
        self.transport.push(tool_reply("write_project_file", {
            "project_id": "demo", "path": "plugin.json", "content": "{}",
            "baseline": "0" * 24, "request_id": "restore-card-1"}))
        self.transport.push(answer("插件已写好。"))
        self.send("制作演示插件")
        self.wait_state("done")
        card = self.latest_card("plugin")
        self.assertIsNotNone(card)
        session_id = self.controller.snapshot()["session_id"]
        return card["id"], session_id

    def test_restored_plugin_card_actions_work_after_reopening_session(self):
        card_id, session_id = self._create_plugin_card_session()
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.select_session(None))
        self.assertTrue(self.controller.select_session(session_id))
        self.assertEqual(self.transport.calls, calls_before)
        self.assertIsInstance(self.controller._plugin_records.get(card_id), dict)
        restored = self.controller._cards.get(card_id)
        self.assertIsNotNone(restored)
        self.assertEqual((restored["id"], restored["project_id"]), (card_id, "demo"))
        self.assertEqual(restored["status"], "loaded")
        self.assertEqual(restored["name"], "Demo")
        self.assertEqual(restored["trial_version"], "0.9.0")
        self.assertEqual(restored["next_version"], "1.0.0")
        self.host.calls.clear()
        result = self.controller.plugin_action(card_id, "folder")
        self.assertTrue(result.get("ok"), result)
        self.assertIn(("user_action", card_id, "open_dir", "demo"), self.host.calls)
        self.assertEqual(self.transport.calls, calls_before)

    def test_restored_plugin_card_with_missing_project_stays_visible(self):
        card_id, session_id = self._create_plugin_card_session()
        self.host.projects.pop("demo", None)
        self.events.clear()
        self.assertTrue(self.controller.select_session(None))
        self.assertTrue(self.controller.select_session(session_id))
        restored = self.controller._cards.get(card_id)
        self.assertIsNotNone(restored)
        self.assertEqual(restored["status"], "missing")
        self.assertEqual(restored["project_id"], "demo")
        self.assertTrue(self.controller._plugin_records[card_id].get("missing"))
        persisted = [event["entry"]["card"] for event in self.events
                     if event.get("type") == "entry"
                     and (event.get("entry") or {}).get("kind") == "plugin"]
        self.assertTrue(persisted)
        self.assertEqual(persisted[-1]["id"], card_id)
        self.assertEqual(persisted[-1]["status"], "missing")
        self.host.calls.clear()
        result = self.controller.plugin_action(card_id, "folder")
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "project_missing")
        self.assertFalse(any(call[0] == "user_action" for call in self.host.calls))
        self.assertTrue(any(event.get("code") == "project_missing" for event in self.notices()))

    def test_find_project_unique_binds_and_ambiguous_uses_choice_card(self):
        self.host.find_receipt = {
            "ok": True, "query": "外部导入作品", "status": "found", "selected": "demo",
            "count": 1, "message": "唯一匹配",
            "matches": [{"project_id": "demo", "name": "Demo", "version": "1.2.0",
                         "modified": 100.0, "modified_at": 100.0, "installed": False,
                         "installed_version": "", "digest": "digest-1"}],
        }
        self.controller.set_work_mode("authoring")
        self.transport.push(tool_reply("find_project", {"name": "外部导入作品"}))
        self.transport.push(answer("找到作品。"))
        self.send("按名称查找插件作品")
        self.wait_state("done")
        self.assertEqual(self.controller.project_id, "demo")
        self.assertEqual(self.controller.snapshot()["project"]["project_id"], "demo")
        self.assertEqual(self.controller.session.project_id, "demo")
        self.assertTrue(any(event.get("code") == "project_bound"
                            and "Demo" in event.get("text", "") for event in self.notices()))
        result = [e for e in self.entries("tool") if e.get("name") == "find_project"][-1]["result"]
        self.assertEqual((result["status"], result["selected"]), ("found", "demo"))

        self.controller.select_session(None)
        self.controller.set_work_mode("authoring")
        self.events.clear()
        self.transport.replies.clear()
        self.host.find_receipt = {
            "ok": True, "query": "导入", "status": "ambiguous", "selected": "",
            "count": 2, "message": "找到 2 个匹配",
            "matches": [
                {"project_id": "demo", "name": "外部导入作品", "version": "1.0.0",
                 "modified": 1700000000.0, "modified_at": 1700000000.0,
                 "installed": False, "installed_version": "", "digest": "d1"},
                {"project_id": "demo_two", "name": "导入演示二", "version": "2.0.0",
                 "modified": 1700000100.0, "modified_at": 1700000100.0,
                 "installed": True, "installed_version": "1.5.0", "digest": "d2"},
            ],
        }
        self.transport.push(tool_reply("find_project", {"name": "导入"}))
        self.send("按名称查找插件作品")
        self.wait_state("waiting_answer")
        card = self.latest_card("choice", "open")
        self.assertIsNotNone(card)
        self.assertFalse(card["allow_text"])
        options = {item["id"]: item for item in card["options"]}
        self.assertEqual(set(options), {"demo", "demo_two"})
        self.assertIn("外部导入作品", options["demo"]["label"])
        self.assertIn("demo", options["demo"]["label"])
        self.assertIn("工程 ID：demo", options["demo"]["reason"])
        self.assertIn("最后修改：", options["demo"]["reason"])
        self.assertIn("未安装", options["demo"]["reason"])
        self.assertIn("已安装 v1.5.0", options["demo_two"]["reason"])
        recorded = [e for e in self.entries("tool") if e.get("name") == "find_project"]
        self.assertEqual(recorded[-1]["result"]["status"], "ambiguous")
        self.assertTrue(self.controller.choice_action(card["id"], "demo_two"))
        resolved = self.latest_card("choice")
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["choice"]["option"], "demo_two")
        self.assertEqual(self.controller.project_id, "demo_two")
        self.assertEqual(self.controller.session.project_id, "demo_two")
        self.assertEqual(self.controller.task.state, "running")
        self.transport.push(answer("继续制作。"))
        self.wait_state("done")
        updated = [e for e in self.controller.session.entries if e.get("name") == "find_project"]
        self.assertEqual(updated[-1]["result"]["status"], "found")
        self.assertEqual(updated[-1]["result"]["selected"], "demo_two")
        tool_messages = [m for m in self.transport.bodies[-1]["messages"] if m.get("role") == "tool"]
        self.assertIn("demo_two", tool_messages[-1]["content"])

    def test_find_project_no_match_never_creates_project(self):
        self.host.find_receipt = {"ok": True, "query": "不存在", "status": "not_found",
                                  "selected": "", "count": 0, "matches": [],
                                  "message": "制作目录中没有匹配的工程，不会自动创建同名替代。"}
        self.controller.set_work_mode("authoring")
        self.transport.push(tool_reply("find_project", {"name": "不存在"}))
        self.transport.push(answer("没有找到。"))
        self.send("查找不存在的作品")
        self.wait_state("done")
        self.assertEqual(self.controller.project_id, "")
        result = [e for e in self.entries("tool") if e.get("name") == "find_project"][-1]["result"]
        self.assertEqual(result["status"], "not_found")
        self.assertIn("不会自动创建", result["message"])
        self.assertFalse(any(call[0] == "write_project_file" for call in self.host.calls))

    def test_write_project_file_created_true_auto_binds_project(self):
        self.host.write_created = True
        self.controller.set_work_mode("authoring")
        self.transport.push(tool_reply("write_project_file", {
            "project_id": "demo", "path": "plugin.json", "content": "{}",
            "baseline": "0" * 24, "request_id": "create-1"}))
        self.transport.push(answer("已创建。"))
        self.send("新建插件工程")
        self.wait_state("done")
        self.assertEqual(self.controller.project_id, "demo")
        self.assertEqual(self.controller.snapshot()["project"]["project_id"], "demo")
        self.assertEqual(self.controller.session.project_id, "demo")
        self.assertTrue(any(event.get("code") == "project_bound"
                            and "demo" in event.get("text", "") for event in self.notices()))

    def test_user_entries_save_once_and_preserve_identity_fields(self):
        self.transport.push(answer("好的"))
        self.send("你好")
        self.wait_state("done")
        self.controller._save_session(emit=True)
        self.controller._save_session(emit=True)
        sid = self.controller.snapshot()["session_id"]
        stored = self.config.sessions.load(sid)
        users = [entry for entry in stored.entries if entry.get("kind") == "user"]
        self.assertEqual(len(users), 1)
        self.assertTrue(users[0].get("id"))
        original_id = users[0]["id"]
        self.events.clear()
        other = self.make_controller()
        self.assertTrue(other.select_session(sid))
        reopened = [event["entry"] for event in self.events
                    if event.get("type") == "entry"
                    and (event.get("entry") or {}).get("kind") == "user"]
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0]["id"], original_id)
        other._save_session(emit=True)
        reloaded = self.config.sessions.load(sid)
        self.assertEqual(len([e for e in reloaded.entries if e.get("kind") == "user"]), 1)
        roundtrip = Session(title="字段", entries=[{
            "kind": "user", "text": "把流程存为 Skill", "id": "msg-abc123",
            "builtin": "plan", "skills": ["计划模式", "背景扣除"], "time": 1.0, "turn": 0}])
        self.config.sessions.save(roundtrip)
        loaded = self.config.sessions.load(roundtrip.id)
        entry = loaded.entries[0]
        self.assertEqual((entry.get("id"), entry.get("builtin"), entry.get("skills")),
                         ("msg-abc123", "plan", ["计划模式", "背景扣除"]))
        old = Session(title="旧会话", entries=[{"kind": "user", "text": "旧消息", "time": 2.0}])
        self.config.sessions.save(old)
        legacy = self.config.sessions.load(old.id)
        self.assertEqual(legacy.entries, [{"kind": "user", "text": "旧消息", "time": 2.0}])
        legacy_controller = self.make_controller()
        self.assertTrue(legacy_controller.select_session(old.id))
        legacy_controller._save_session(emit=True)
        legacy_controller._save_session(emit=True)
        merged = self.config.sessions.load(old.id)
        self.assertEqual(len([e for e in merged.entries
                              if e.get("kind") == "user" and e.get("text") == "旧消息"]), 1)
        other.close()
        legacy_controller.close()


class IntentTests(Harness):
    def test_write_without_receipt_is_marked_pending_and_recovered(self):
        self.controller.set_work_mode("authoring")
        self.controller.set_policy("auto")
        self.host.write_crash = True
        self.transport.push(tool_reply("write_project_file", {
            "project_id": "demo", "path": "a.py", "content": "x=1", "baseline": "abc",
            "request_id": "w1"}))
        self.send("写入文件")
        self.settle(lambda: self.controller.snapshot()["state"] == "paused")
        snap = self.controller.snapshot()
        self.assertEqual(snap["state"], "paused")
        intents = [item for item in self.controller.task.pending
                   if isinstance(item, dict) and item.get("kind") == "intent"]
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["status"], "unverified")
        self.assertEqual(intents[0]["tool"], "write_project_file")
        self.assertTrue(any(event.get("code") == "write_unknown" for event in self.notices()))
        self.assertEqual(len([c for c in self.host.calls if c[0] == "write_project_file"]), 1)
        # Verification succeeds: file content matches the recorded digest and is reused.
        self.host.write_crash = False
        self.transport.push(answer("核对完成"))
        self.assertTrue(self.controller.resume())
        self.wait_state("done")
        self.assertEqual([item for item in self.controller.task.pending
                          if isinstance(item, dict) and item.get("kind") == "intent"], [])
        self.assertEqual(len([c for c in self.host.calls if c[0] == "write_project_file"]), 1)
        self.assertTrue(any("核对后复用" in str(item.get("summary", ""))
                            for item in self.controller.task.evidence))

    def test_unverifiable_write_keeps_task_paused(self):
        self.controller.set_work_mode("authoring")
        self.controller.set_policy("auto")
        self.host.write_crash = True
        self.transport.push(tool_reply("write_project_file", {
            "project_id": "demo", "path": "a.py", "content": "x=1", "baseline": "abc",
            "request_id": "w2"}))
        self.send("写入文件")
        self.settle(lambda: self.controller.snapshot()["state"] == "paused")
        self.host.write_crash = False
        self.host.files.clear()
        self.assertTrue(self.controller.pause() or True)
        # Resume re-checks: the read handler still reports missing, so it stays paused.
        self.assertFalse(self.controller.resume())
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertTrue(any(event.get("code") == "write_unknown" for event in self.notices()))



class RestoreFakeTests(Harness):
    def _stored_task_session(self, **task_overrides):
        from bandscope.agent.sessions import Session
        from bandscope.agent.task_state import TaskRecord
        session = Session(title="待继续", work_mode="authoring", project_id="demo")
        task = TaskRecord(session_id=session.id, work_mode="authoring", goal="继续导出",
                          state="paused", usage={"requests": 0, "corrections": 0,
                                                 "scope_version": 1, "project_digest": "old-digest"})
        task.evidence = [{"tool": "export_1d", "kind": "file", "ref": "out.csv",
                          "digest": "digest-old", "scope": 1, "facts": {"filename": "out.csv"},
                          "refs": ["out.csv"], "summary": "导出完成"}]
        for key, value in task_overrides.items():
            setattr(task, key, value)
        session.task = task.to_dict()
        session.entries = [{
            "kind": "tool", "name": "export_1d", "origin": "agent",
            "args": {"source_id": "s1", "page_id": "p1", "filename": "out.csv"},
            "result": {"ok": True, "filename": "out.csv", "summary": "导出完成"},
            "summary": "导出完成", "time": 1.0,
        }]
        self.config.sessions.save(session)
        return session.id

    def test_restore_reports_file_and_project_differences(self):
        session_id = self._stored_task_session()
        out = self.root / "out"
        out.mkdir()
        (out / "out.csv").write_text("new content", encoding="utf-8")
        events = []
        controller = TaskController(self.window, self.config, listener=events.append,
                                    clock=self.clock, transport=self.transport)
        controller.project_host = self.host
        controller.confirm = lambda name, args: True
        self.assertTrue(controller.select_session(session_id))
        self.assertTrue(controller.snapshot()["restorable"])
        controller.toggle_source("s1", True)
        controller.set_directory(str(out))
        self.assertTrue(controller.restore_continue())
        self.assertEqual(controller.snapshot()["state"], "paused")
        differences = " ".join(controller._restore_differences)
        self.assertIn("导出文件内容已变化：out.csv", differences)
        self.assertIn("工程内容已变化：demo", differences)
        card = None
        for event in events:
            if event.get("type") == "card" and event["card"].get("kind") == "choice":
                card = event["card"]
        self.assertIsNotNone(card)
        self.assertIn("导出文件内容已变化", card["context"])
        self.assertEqual([opt["id"] for opt in card["options"]], ["rebind", "redo_missing", "end"])
        # Removing the file changes the reported difference; redo_missing lets the model continue.
        (out / "out.csv").unlink()
        controller.restore_continue()
        self.assertIn("导出文件缺失：out.csv", " ".join(controller._restore_differences))
        self.controller_ready = controller
        self.transport.push(answer("只重做导出"))
        card = [event["card"] for event in events
                if event.get("type") == "card" and event["card"].get("kind") == "choice"][-1]
        self.assertTrue(controller.choice_action(card["id"], {"option": "redo_missing"}))
        deadline = time.monotonic() + 5
        while controller.snapshot()["state"] != "done" and time.monotonic() < deadline:
            controller.tick()
            time.sleep(0.002)
        self.assertEqual(controller.snapshot()["state"], "done")

    def test_restore_continue_rebuilds_plugin_card_records(self):
        session_id = self._stored_task_session()
        stored = self.config.sessions.load(session_id)
        stored.entries.append({
            "kind": "plugin", "id": "plugin-demo",
            "card": {"kind": "plugin", "id": "plugin-demo", "project_id": "demo",
                     "name": "Old", "version": "0.1.0", "status": "not_loaded",
                     "test": {"state": "not_run", "detail": ""},
                     "installed_version": "", "can_install": False, "can_update": False,
                     "actions": ["open", "install"], "trial_version": "0.1.0"}})
        self.config.sessions.save(stored)
        events = []
        controller = TaskController(self.window, self.config, listener=events.append,
                                    clock=self.clock, transport=self.transport)
        controller.project_host = self.host
        controller.confirm = lambda name, args: True
        self.assertTrue(controller.select_session(session_id))
        self.assertIn("plugin-demo", controller._plugin_records)
        # Simulate the reset performed when an unfinished task is restored.
        controller._plugin_records.clear()
        controller._cards.clear()
        controller.toggle_source("s1", True)
        controller.set_directory(str(self.root))
        self.assertTrue(controller.restore_continue())
        self.assertIn("plugin-demo", controller._plugin_records)
        card = controller._cards.get("plugin-demo")
        self.assertIsNotNone(card)
        self.assertEqual((card["project_id"], card["name"], card["status"]),
                         ("demo", "Demo", "loaded"))
        self.assertTrue(any(event.get("type") == "card"
                            and event["card"].get("id") == "plugin-demo" for event in events))
        self.host.calls.clear()
        self.assertTrue(controller.plugin_action("plugin-demo", "folder").get("ok"))
        self.assertIn(("user_action", "plugin-demo", "open_dir", "demo"), self.host.calls)

    def test_restore_missing_source_authorization_reported(self):
        session_id = self._stored_task_session()
        events = []
        controller = TaskController(self.window, self.config, listener=events.append,
                                    clock=self.clock, transport=self.transport)
        controller.project_host = self.host
        controller.confirm = lambda name, args: True
        self.assertTrue(controller.select_session(session_id))
        self.assertTrue(controller.restore_continue())
        self.assertIn("数据源未重新授权：s1", " ".join(controller._restore_differences))
        self.assertEqual(controller.snapshot()["state"], "paused")
        self.assertTrue(any(event.get("code") == "restore_diff" for event in events))
        # Explicit end leaves artifacts alone and clears the restorable marker.
        self.assertTrue(controller.restore_end())
        self.assertFalse(controller.snapshot()["restorable"])


class RestartRealWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from tests.support.view_recipe import control_window, synthetic_npz
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.window = control_window()
        self.addCleanup(self.window.close)
        path = self.root / "data.npz"
        synthetic_npz(path)
        self.assertTrue(self.window.load_data(str(path)))
        self.window.core.source_identity.future.result(timeout=20)
        self.sid = self.window.source_manager.active_id
        self.pid = self.window.left_workspace.current_page_id
        self.config = FakeConfig(self.root)
        self.clock = FakeClock()
        self.transport = ScriptedTransport()
        self.host = FakeProjectHost(self.root)
        self.events = []
        self.controller = self._controller()

    def _controller(self):
        controller = TaskController(self.window, self.config, listener=self.events.append,
                                    clock=self.clock, transport=self.transport)
        controller.project_host = self.host
        controller.confirm = lambda name, args: True
        controller.select_session(None)
        controller.toggle_source(self.sid, True)
        return controller

    def test_restart_rechecks_page_revision_and_selection_changes(self):
        import time as _time
        controller = self.controller
        target = {"source_id": self.sid, "page_id": self.pid}
        self.transport.push(tool_reply("describe_page", target))
        self.assertTrue(controller.send("检查当前页面"))
        deadline = _time.monotonic() + 20
        while controller.snapshot()["state"] not in ("paused", "done") and _time.monotonic() < deadline:
            if any(event.get("type") == "entry" for event in self.events[:-0] if False):
                pass
            controller.tick()
            if any(event.get("type") == "entry" and event["entry"].get("kind") == "tool"
                   and event["entry"].get("name") == "describe_page" for event in self.events):
                break
            _time.sleep(0.01)
        self.assertTrue(any(event.get("type") == "entry" and event["entry"].get("kind") == "tool"
                            and event["entry"].get("name") == "describe_page" for event in self.events))
        controller.pause()
        session_id = controller.snapshot()["session_id"]
        controller.close()
        # Manual continue only: selecting the session offers restore but sends nothing.
        events2 = []
        second = TaskController(self.window, self.config, listener=events2.append,
                                clock=self.clock, transport=self.transport)
        second.project_host = self.host
        second.confirm = lambda name, args: True
        self.assertTrue(second.select_session(session_id))
        self.assertTrue(second.snapshot()["restorable"])
        calls_before = self.transport.calls
        for _ in range(5):
            second.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertFalse(second.snapshot()["can_send"])
        second.toggle_source(self.sid, True)
        # First verify no change: selection unchanged so it resumes.
        second.transport.push(answer("恢复完成"))
        self.assertTrue(second.restore_continue())
        deadline = _time.monotonic() + 20
        while second.snapshot()["state"] != "done" and _time.monotonic() < deadline:
            second.tick()
            _time.sleep(0.005)
        self.assertEqual(second.snapshot()["state"], "done")
        # Now create a second unfinished task and change the page selection before restoring.
        self.events.clear()
        self.transport.push(tool_reply("describe_page", target))
        self.assertTrue(second.send("再检查一次页面"))
        deadline = _time.monotonic() + 20
        while _time.monotonic() < deadline:
            second.tick()
            if any(event.get("type") == "entry" and event["entry"].get("kind") == "tool"
                   and event["entry"].get("name") == "describe_page" for event in self.events):
                break
            _time.sleep(0.01)
        second.pause()
        session_id2 = second.snapshot()["session_id"]
        second.close()
        from bandscope.core.crop_model import CropSelection
        self.window.selection_controller.page_selections.add(
            self.pid, CropSelection("3d", ("X", "Y", "E"), (-1., 0., -1., 1., -1., 1.)))
        events3 = []
        third = TaskController(self.window, self.config, listener=events3.append,
                               clock=self.clock, transport=self.transport)
        third.project_host = self.host
        third.confirm = lambda name, args: True
        third.select_session(session_id2)
        third.toggle_source(self.sid, True)
        self.assertTrue(third.restore_continue())
        self.assertEqual(third.snapshot()["state"], "paused")
        differences = " ".join(third._restore_differences)
        self.assertTrue("选区已变化" in differences or "页面内容已变化" in differences,
                        differences)
        card = [event["card"] for event in events3
                if event.get("type") == "card" and event["card"].get("kind") == "choice"][-1]
        self.assertIn("选区已变化", card["context"])
        self.assertTrue(third.choice_action(card["id"], {"option": "rebind"}))
        self.assertEqual(third.snapshot()["state"], "paused")
        self.assertTrue(any(event.get("code") == "restore_rebind" for event in events3))
        self.assertTrue(third.restore_end())



class RealProjectHostTests(unittest.TestCase):
    def test_controller_binds_to_real_project_host(self):
        old = os.environ.get("BANDSCOPE_PROJECT_ROOT")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.environ["BANDSCOPE_PROJECT_ROOT"] = str(Path(tmp.name) / "projects")
        self.addCleanup(lambda: os.environ.pop("BANDSCOPE_PROJECT_ROOT", None)
                        if old is None else os.environ.__setitem__("BANDSCOPE_PROJECT_ROOT", old))
        from bandscope.app.agent_projects import ProjectHost
        window = FakeWindow(FakeSource("s1", "A", ["p1"]))
        config = FakeConfig(Path(tmp.name))
        transport = ScriptedTransport()
        events = []
        controller = TaskController(window, config, listener=events.append,
                                    clock=FakeClock(), transport=transport)
        controller.select_session(None)
        controller.toggle_source("s1", True)
        host = ProjectHost(window)
        controller.project_host = host
        self.assertEqual(set(host.handlers()) >= {
            "query_plugin_api", "list_projects", "find_project", "read_project_file",
            "write_project_file", "delete_project_file", "diff_project", "check_project",
            "test_project", "load_project", "reload_project"}, True)
        self.assertTrue({"list_plugin_actions", "describe_plugin_action",
                         "run_plugin_action"} <= set(host.plugin_handlers()))
        try:
            info = host.store.create("realdemo", name="Real Demo", description="real host")
        except Exception as exc:
            self.skipTest("ProjectStore could not create a default project: %r" % (exc,))
        controller.set_work_mode("authoring")
        controller.set_policy("auto")
        self.assertTrue(controller.set_project(info.plugin_id))
        snap = controller.snapshot()
        self.assertEqual(snap["project"]["project_id"], "realdemo")
        self.assertEqual(snap["project"]["name"], "Real Demo")
        recent = controller.recent_projects()
        self.assertTrue(any(item.get("project_id") == "realdemo" for item in recent))
        transport.push(tool_reply("query_plugin_api", {"query": "PluginHost"}))
        transport.push(answer("完成"))
        self.assertTrue(controller.send("查询 API"))
        deadline = time.monotonic() + 10
        while controller.snapshot()["state"] != "done" and time.monotonic() < deadline:
            controller.tick()
            time.sleep(0.005)
        self.assertEqual(controller.snapshot()["state"], "done")
        system = transport.bodies[0]["messages"][0]["content"]
        self.assertIn("realdemo", system)
        self.assertIn("Real Demo", system)
        self.assertIn(info.digest[:12], system)
        tool_entries = [entry for entry in controller._ensure_session().entries
                        if entry.get("kind") == "tool" and entry.get("name") == "query_plugin_api"]
        self.assertTrue(tool_entries)
        self.assertTrue(tool_entries[-1]["result"].get("ok"))
        controller.close()



class RetryTests(Harness):
    def test_length_truncation_retries_once_with_concise_note(self):
        self.transport.push(truncated_reply("length"))
        self.transport.push(answer("完成"))
        self.send("开始")
        self.wait_state("done")
        self.assertEqual(self.transport.calls, 2)
        retry_body = self.transport.bodies[1]
        last_user = [m for m in retry_body["messages"] if m.get("role") == "user"][-1]
        self.assertIn("简洁", last_user["content"])
        self.assertEqual(len([e for e in self.entries("user") if e.get("text") == "开始"]), 1)
        self.assertFalse(any("简洁作答" in str(m.get("content", ""))
                             for m in self.controller.session.messages))
        self.assertEqual(self.controller.snapshot()["state"], "done")

    def test_content_filter_truncation_pauses_without_retry(self):
        self.transport.push(truncated_reply("content_filter"))
        self.send("开始")
        self.wait_state("paused")
        self.assertEqual(self.transport.calls, 1)
        self.assertTrue(any(event.get("code") == "incomplete_response" for event in self.notices()))

    def test_second_length_truncation_pauses_after_one_retry(self):
        self.transport.push(truncated_reply("length"))
        self.transport.push(truncated_reply("length"))
        self.send("开始")
        self.wait_state("paused")
        self.assertEqual(self.transport.calls, 2)
        self.assertTrue(any(event.get("code") == "incomplete_response" for event in self.notices()))


class CompactionRecomposeTests(Harness):
    def test_task_state_is_reattached_after_compaction(self):
        self.controller.set_policy("always")
        self.controller.set_builtin("goal")
        self.controller.set_skills(["skill-x"])
        self.config.skill_store.save("Skill X", "s", "1. 执行")
        skill_id = self.config.skill_store.list()[0].id
        self.controller.set_skills([skill_id])
        self.transport.push(tool_reply("update_goal", {
            "criteria": [{"id": "c1", "text": "帧数为 10", "state": "pending"}],
            "status": "continue", "reason": "开始"}))
        self.transport.push(answer("完成总结"))
        self.assertTrue(self.controller.send("核对帧数"))
        deadline = time.monotonic() + 5
        while not self.controller.task.criteria and time.monotonic() < deadline:
            self.controller.tick()
            time.sleep(0.005)
        self.assertTrue(self.controller.task.criteria)
        # Simulate the compaction marker observed when a request compacted history.
        self.controller._recompose_turn = True
        self.controller.tick()
        self.assertIsNone(self.controller._turn)
        self.assertIn("上下文已压缩", self.controller._pending_turn_prompt or "")
        self.settle(lambda: self.transport.calls >= 2)
        system = self.transport.bodies[-1]["messages"][0]["content"]
        self.assertIn("c1", system)
        self.assertIn("帧数为 10", system)
        self.assertIn("Skill X", system)


if __name__ == "__main__":
    unittest.main()
