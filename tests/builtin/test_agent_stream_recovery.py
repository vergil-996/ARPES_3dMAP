# -*- coding: utf-8 -*-
"""R20：截断续写、参数校验回喂与回合护栏（离屏、合成数据、确定性离线替身）。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtWidgets

from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.deepseek import (
    CONTINUATION_PROMPT,
    MAX_CONTINUATIONS,
    MAX_TURN_CONTINUATIONS,
    MAX_VALIDATION_FAILURES,
    MIN_CONTEXT,
    OUTPUT_TOKENS,
    SUMMARY_INSTRUCTION,
    Settings,
    Turn,
    estimate_tokens,
)
from bandscope.builtin.agent.skills import SkillStore
from bandscope.builtin.agent.tools import Rejected, Tool
from bandscope.kernel.lifecycle import KernelRuntime

from tests.builtin.test_agent_support import probe_manifest


def reply(content="", calls=None, finish=None, usage=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    if finish is None:
        finish = "tool_calls" if calls else "stop"
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
    }


def call(call_id, name, args=None, raw=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": raw if raw is not None else json.dumps(args or {}, ensure_ascii=False),
        },
    }


class TurnRecoveryTests(unittest.TestCase):
    settings = Settings(key="", endpoint="http://localhost", model="deepseek-flash")

    def tool(self):
        return Tool("echo", {"text": {"type": "string"}}, ("text",))

    def script(self, responses):
        queue = list(responses)
        seen = []

        def transport(settings, body, timeout, on_delta=None):
            seen.append(dict(body, messages=list(body["messages"])))
            if not queue:
                raise AssertionError("unexpected extra model request")
            item = queue.pop(0)
            return item(settings, body) if callable(item) else item

        return transport, seen

    def exchange(self, turn, transport):
        return turn.receive(turn.request(transport=transport))

    def test_truncated_text_reply_continues_in_same_turn(self):
        turn = Turn(self.settings, {}, "go")
        transport, seen = self.script([
            reply("前半段", finish="length", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}),
            reply("后半段", finish="stop", usage={"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23}),
        ])
        self.assertIsNone(self.exchange(turn, transport))
        self.assertEqual(turn.continuations, 1)
        self.assertEqual(self.exchange(turn, transport), "后半段")
        self.assertEqual(len(seen), 2)
        self.assertEqual(turn.continuations, 0)
        self.assertEqual([m["content"] for m in turn.messages if m["role"] == "assistant"], ["前半段", "后半段"])
        users = [m for m in turn.messages if m["role"] == "user"]
        self.assertEqual(users[-1]["content"], CONTINUATION_PROMPT)
        self.assertTrue(any(m.get("content") == CONTINUATION_PROMPT for m in seen[1]["messages"]))
        self.assertTrue(any(m.get("content") == "前半段" for m in seen[1]["messages"]))
        self.assertEqual([item["finish_reason"] for item in turn.requests], ["length", "stop"])

    def test_truncated_tool_call_keeps_complete_call_and_discards_partial(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        calls = [
            call("c1", "echo", {"text": "ok"}),
            call("c2", "echo", raw='{"text": "半截'),
        ]
        transport, seen = self.script([reply("说明", calls=calls, finish="length"), reply("结束。")])
        self.assertIsNone(self.exchange(turn, transport))
        self.assertEqual([item[0] for item in turn.pending], ["c1"])
        self.assertNotIn("c2", turn._calls)
        self.assertNotIn("c2", turn._outstanding)

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True, "text": args.get("text")}

        session = Session()
        result = turn.execute_next(session)
        self.assertEqual(result[0], "echo")
        self.assertEqual(session.calls, [("echo", {"text": "ok"})])
        self.assertEqual(turn.pending, [])
        assistant = turn.messages[-3]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"], "说明")
        self.assertEqual([item["id"] for item in assistant["tool_calls"]], ["c1"])
        self.assertEqual(turn.messages[-2]["role"], "tool")
        self.assertEqual(turn.messages[-1], {"role": "user", "content": CONTINUATION_PROMPT})
        self.assertEqual(self.exchange(turn, transport), "结束。")
        self.assertEqual(len(seen), 2)
        self.assertEqual(session.calls, [("echo", {"text": "ok"})])

    def test_validation_failure_receipt_is_fed_back_without_execution(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        transport, seen = self.script([
            reply("", calls=[call("c1", "echo", {})], finish="tool_calls"),
            reply("已修正"),
        ])
        self.assertIsNone(self.exchange(turn, transport))
        admission = turn.admission_result("c1")
        self.assertEqual(admission["error_code"], "invalid_arguments")
        self.assertIn("next_action", admission)

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

        session = Session()
        result = turn.execute_next(session)
        self.assertEqual(session.calls, [])
        self.assertEqual(result[2]["error_code"], "invalid_arguments")
        self.assertIn("next_action", result[2])
        self.assertEqual(turn.messages[-1]["role"], "tool")
        self.assertIn("next_action", turn.messages[-1]["content"])
        self.assertEqual(self.exchange(turn, transport), "已修正")
        self.assertEqual(len(seen), 2)

    def test_validation_failures_are_bounded_per_turn(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        responses = [reply("", calls=[call(f"c{index}", "echo", {})], finish="tool_calls")
                     for index in range(MAX_VALIDATION_FAILURES + 1)]

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

        session = Session()
        transport, seen = self.script(responses)
        for _ in range(MAX_VALIDATION_FAILURES):
            self.assertIsNone(self.exchange(turn, transport))
            turn.execute_next(session)
        with self.assertRaises(Rejected) as caught:
            self.exchange(turn, transport)
        self.assertEqual(caught.exception.code, "invalid_arguments")
        self.assertEqual(caught.exception.details.get("reason"), "retry_limit")
        self.assertIn(str(MAX_VALIDATION_FAILURES), str(caught.exception.details.get("message", "")))
        self.assertEqual(session.calls, [])
        self.assertEqual(len(seen), MAX_VALIDATION_FAILURES + 1)

    def test_continuation_budget_resets_after_complete_reply(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        transport, seen = self.script([
            reply("片段一", finish="length"),
            reply("", calls=[call("c1", "echo", {"text": "ok"})], finish="tool_calls"),
            reply("片段二", finish="length"),
            reply("完成"),
        ])

        class Session:
            def call(self, name, args):
                return {"ok": True, "text": args.get("text")}

        self.assertIsNone(self.exchange(turn, transport))
        self.assertIsNone(self.exchange(turn, transport))
        turn.execute_next(Session())
        self.assertEqual(turn.continuations, 0)
        self.assertIsNone(self.exchange(turn, transport))
        self.assertEqual(turn.continuations, 1)
        self.assertEqual(self.exchange(turn, transport), "完成")
        self.assertEqual(len(seen), 4)

    def test_truncated_continuation_limit_raises_explicit_incomplete_response(self):
        turn = Turn(self.settings, {}, "go")
        transport, seen = self.script([reply("片段", finish="length") for _ in range(MAX_CONTINUATIONS + 1)])
        for _ in range(MAX_CONTINUATIONS):
            self.assertIsNone(self.exchange(turn, transport))
        with self.assertRaises(Rejected) as caught:
            self.exchange(turn, transport)
        self.assertEqual(caught.exception.code, "incomplete_response")
        self.assertEqual(caught.exception.details.get("continuations"), MAX_CONTINUATIONS)
        message = str(caught.exception.details.get("message", ""))
        self.assertIn(str(MAX_CONTINUATIONS), message)
        self.assertIn("续写", message)
        self.assertEqual(len(seen), MAX_CONTINUATIONS + 1)
        self.assertEqual(turn.requests[-1]["error"], "incomplete_response")

    def test_content_filter_is_hard_rejected_without_continuation(self):
        turn = Turn(self.settings, {}, "go")
        transport, seen = self.script([reply("", finish="content_filter")])
        with self.assertRaises(Rejected) as caught:
            self.exchange(turn, transport)
        self.assertEqual(caught.exception.code, "incomplete_response")
        self.assertEqual(turn.continuations, 0)
        self.assertEqual(turn.turn_continuations, 0)
        self.assertEqual(len(seen), 1)
        self.assertFalse(any(m.get("content") == CONTINUATION_PROMPT for m in turn.messages))

    def test_continuation_respects_budget_guard(self):
        # Phase 3 deducts estimated input from remaining budget; size budget dynamically so turn 1 fits and turn 2 stops.
        probe = Turn(self.settings, {}, "go")
        input_est = probe._size()
        turn = Turn(self.settings, {}, "go", budget=input_est + 400)
        transport, seen = self.script([
            reply("半段", finish="length", usage={"prompt_tokens": 250, "completion_tokens": 50, "total_tokens": 300}),
        ])
        self.assertIsNone(self.exchange(turn, transport))
        with self.assertRaises(Rejected) as caught:
            turn.request(transport=transport)
        self.assertEqual(caught.exception.code, "budget_exceeded")
        self.assertEqual(len(seen), 1)

    def test_continuation_respects_context_window_guard(self):
        oversized = Turn(self.settings, {}, "长" * 40000, context=MIN_CONTEXT)
        transport, seen = self.script([reply("x")])
        with self.assertRaises(Rejected) as caught:
            oversized.request(transport=transport)
        self.assertEqual(caught.exception.code, "context_exceeded")
        self.assertEqual(seen, [])

        turn = Turn(self.settings, {}, "go", context=MIN_CONTEXT)
        summaries = []
        bodies = []

        def contextual_transport(settings, body, timeout, on_delta=None):
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                summaries.append(dict(body, messages=list(body["messages"])))
                return reply("摘要")
            bodies.append(dict(body, messages=list(body["messages"])))
            if len(bodies) == 1:
                return reply("部分", finish="length",
                             usage={"prompt_tokens": 7000, "completion_tokens": 500, "total_tokens": 7500})
            return reply("完成")

        self.assertIsNone(self.exchange(turn, contextual_transport))
        self.assertEqual(self.exchange(turn, contextual_transport), "完成")
        self.assertEqual(len(summaries), 1)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(len(turn.compactions), 1)
        self.assertTrue(any(m.get("content") == CONTINUATION_PROMPT for m in bodies[1]["messages"]))
        self.assertLessEqual(bodies[1]["max_tokens"], OUTPUT_TOKENS)
        self.assertLess(estimate_tokens(bodies[1]["messages"]), MIN_CONTEXT)


    def test_continuation_recovers_within_raised_single_chain_limit(self):
        turn = Turn(self.settings, {}, "go")
        responses = [reply(f"片段{index}", finish="length") for index in range(MAX_CONTINUATIONS)]
        responses.append(reply("后半段"))
        transport, seen = self.script(responses)
        for index in range(MAX_CONTINUATIONS):
            self.assertIsNone(self.exchange(turn, transport))
            self.assertEqual(turn.continuations, index + 1)
            self.assertEqual(turn.turn_continuations, index + 1)
        self.assertEqual(self.exchange(turn, transport), "后半段")
        self.assertEqual(turn.continuations, 0)
        self.assertEqual(turn.turn_continuations, MAX_CONTINUATIONS)
        self.assertEqual(len(seen), MAX_CONTINUATIONS + 1)
        self.assertEqual(turn.requests[-1]["finish_reason"], "stop")

    def test_turn_total_continuation_limit_raises_explicit_error(self):
        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        responses, plan = [], []
        left, chain = MAX_TURN_CONTINUATIONS, 0
        while left > 0:
            count = min(MAX_CONTINUATIONS, left)
            plan.append(count)
            responses.extend(reply("片段", finish="length") for _ in range(count))
            responses.append(reply("", calls=[call(f"ok{chain}", "echo", {"text": "ok"})],
                                   finish="tool_calls"))
            left -= count
            chain += 1
        responses.append(reply("又一次截断", finish="length"))
        transport, seen = self.script(responses)
        session = Session()
        for count in plan:
            for _ in range(count):
                self.assertIsNone(self.exchange(turn, transport))
            self.assertIsNone(self.exchange(turn, transport))
            turn.execute_next(session)
            self.assertEqual(turn.continuations, 0)
        self.assertEqual(turn.turn_continuations, MAX_TURN_CONTINUATIONS)
        with self.assertRaises(Rejected) as caught:
            self.exchange(turn, transport)
        self.assertEqual(caught.exception.code, "incomplete_response")
        self.assertEqual(caught.exception.details.get("reason"), "turn_continuation_limit")
        self.assertEqual(caught.exception.details.get("continuations"), MAX_TURN_CONTINUATIONS)
        self.assertEqual(caught.exception.details.get("limit"), MAX_TURN_CONTINUATIONS)
        message = str(caught.exception.details.get("message", ""))
        self.assertIn(str(MAX_TURN_CONTINUATIONS), message)
        self.assertIn("总次数", message)
        self.assertEqual(turn.turn_continuations, MAX_TURN_CONTINUATIONS)
        self.assertEqual(session.calls, [("echo", {"text": "ok"})] * len(plan))
        self.assertEqual(len(seen), sum(plan) + len(plan) + 1)

    def test_validation_failures_recover_within_raised_limit(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        responses = [reply("", calls=[call(f"bad{index}", "echo", {})], finish="tool_calls")
                     for index in range(MAX_VALIDATION_FAILURES)]
        responses.append(reply("", calls=[call("ok", "echo", {"text": "ok"})], finish="tool_calls"))
        responses.append(reply("", calls=[call("bad-after", "echo", {})], finish="tool_calls"))
        responses.append(reply("恢复"))
        transport, seen = self.script(responses)

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True, "text": args.get("text")}

        session = Session()
        for _ in range(MAX_VALIDATION_FAILURES):
            self.assertIsNone(self.exchange(turn, transport))
            result = turn.execute_next(session)
            self.assertEqual(result[2]["error_code"], "invalid_arguments")
            self.assertEqual(result[2].get("executed"), False)
        self.assertIsNone(self.exchange(turn, transport))
        result = turn.execute_next(session)
        self.assertTrue(result[2]["ok"])
        self.assertIsNone(self.exchange(turn, transport))
        result = turn.execute_next(session)
        self.assertEqual(result[2]["error_code"], "invalid_arguments")
        self.assertEqual(self.exchange(turn, transport), "恢复")
        self.assertEqual(session.calls, [("echo", {"text": "ok"})])
        self.assertEqual(len(seen), MAX_VALIDATION_FAILURES + 3)

    def test_validation_failures_stop_after_raised_limit_with_count(self):
        turn = Turn(self.settings, {"echo": self.tool()}, "go")
        responses = [reply("", calls=[call(f"bad{index}", "echo", {})], finish="tool_calls")
                     for index in range(MAX_VALIDATION_FAILURES + 1)]
        transport, seen = self.script(responses)

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

        session = Session()
        for _ in range(MAX_VALIDATION_FAILURES):
            self.assertIsNone(self.exchange(turn, transport))
            result = turn.execute_next(session)
            self.assertEqual(result[2]["error_code"], "invalid_arguments")
        with self.assertRaises(Rejected) as caught:
            self.exchange(turn, transport)
        self.assertEqual(caught.exception.code, "invalid_arguments")
        self.assertEqual(caught.exception.details.get("reason"), "retry_limit")
        self.assertEqual(caught.exception.details.get("attempts"), MAX_VALIDATION_FAILURES)
        message = str(caught.exception.details.get("message", ""))
        self.assertIn(str(MAX_VALIDATION_FAILURES), message)
        self.assertIn("超过", message)
        self.assertEqual(session.calls, [])
        self.assertEqual(len(seen), MAX_VALIDATION_FAILURES + 1)

    def test_invalid_arguments_receipt_includes_schema_and_authoring_project(self):
        tool = Tool(
            "test_plugin_interaction",
            {
                "project_id": {"type": "string", "minLength": 1, "maxLength": 64,
                               "pattern": "[a-z][a-z0-9_.-]{1,63}"},
                "timeout": {"type": "number", "minimum": 1, "maximum": 300},
            },
            ("project_id",),
        )
        turn = Turn(self.settings, {"test_plugin_interaction": tool}, "go",
                    focus={"work_mode": "authoring", "project_id": "qa23.demo_view"})
        transport, seen = self.script([
            reply("", calls=[call("c1", "test_plugin_interaction", {"timeout": 15})], finish="tool_calls"),
            reply("已修正"),
        ])
        self.assertIsNone(self.exchange(turn, transport))
        admission = turn.admission_result("c1")
        self.assertEqual(admission["error_code"], "invalid_arguments")
        self.assertEqual(admission["tool"], "test_plugin_interaction")
        self.assertEqual(admission["required_fields"], ["project_id"])
        self.assertIn("project_id", admission["field_types"])
        self.assertIn("string", admission["field_types"]["project_id"])
        self.assertIn("pattern", admission["field_types"]["project_id"])
        self.assertIn("timeout", admission["field_types"])
        self.assertIn("number", admission["field_types"]["timeout"])
        self.assertEqual(admission["current_project_id"], "qa23.demo_view")
        self.assertIn("把 project_id 设为该值", admission["next_action"])
        self.assertEqual(admission.get("executed"), False)

        class Session:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

        session = Session()
        result = turn.execute_next(session)
        self.assertEqual(session.calls, [])
        self.assertFalse(result[2]["ok"])
        self.assertEqual(result[2]["error_code"], "invalid_arguments")
        self.assertEqual(self.exchange(turn, transport), "已修正")
        tool_messages = [message for message in seen[1]["messages"] if message.get("role") == "tool"]
        self.assertTrue(tool_messages)
        fed_back = json.loads(tool_messages[-1]["content"])
        self.assertEqual(fed_back["required_fields"], ["project_id"])
        self.assertEqual(fed_back["current_project_id"], "qa23.demo_view")
        self.assertIn("把 project_id 设为该值", fed_back["next_action"])

    def test_invalid_arguments_receipt_hides_project_outside_authoring_mode(self):
        tool = Tool(
            "test_plugin_interaction",
            {"project_id": {"type": "string", "minLength": 1, "maxLength": 64},
             "timeout": {"type": "number", "minimum": 1, "maximum": 300}},
            ("project_id",),
        )
        turn = Turn(self.settings, {"test_plugin_interaction": tool}, "go",
                    focus={"work_mode": "analysis", "project_id": "qa23.demo_view"})
        transport, seen = self.script([
            reply("", calls=[call("c1", "test_plugin_interaction", {})], finish="tool_calls"),
        ])
        self.assertIsNone(self.exchange(turn, transport))
        admission = turn.admission_result("c1")
        self.assertEqual(admission["required_fields"], ["project_id"])
        self.assertNotIn("current_project_id", admission)
        self.assertNotIn("把 project_id 设为该值", admission["next_action"])
        self.assertEqual(len(seen), 1)


class FakeProviderStore:
    def __init__(self):
        self.providers = []
        self.active = None

    def list(self):
        return list(self.providers), self.active

    def get(self, provider_id):
        return next((item for item in self.providers if item.id == provider_id), None)

    def save(self, provider, *, active=None):
        self.providers = [item for item in self.providers if item.id != provider.id] + [provider]
        if active is not None:
            self.active = active
        elif self.active is None:
            self.active = provider.id

    def set_active(self, provider_id):
        if not any(item.id == provider_id for item in self.providers):
            raise ValueError("Unknown provider id")
        self.active = provider_id

    def delete(self, provider_id):
        self.providers = [item for item in self.providers if item.id != provider_id]
        if self.active == provider_id:
            self.active = self.providers[0].id if self.providers else None


class ControllerRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-r20-")
        self.tmp = Path(self._tmp.name)
        data_root = self.tmp / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.runtime = KernelRuntime(data_root=data_root)
        receipt = self.runtime.boot()
        self.assertTrue(receipt.ok and receipt.healthy, receipt.to_dict())
        instance = self.runtime.active_instance("builtin.agent")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.ar = self.plugin.runtime
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.ar.export_dir = self.export_dir
        self.ar.set_provider_store(FakeProviderStore())
        self.ar.skill_store = SkillStore(root=self.tmp / "skills")
        self.ar.set_authorization_level("auto")
        self.ar.config.set_unsaved(
            Provider("0" * 16, "offline-stand-in", "http://localhost", "deepseek-flash", "")
        )

    def tearDown(self):
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        for _ in range(3):
            self.app.processEvents()
        self._tmp.cleanup()

    def run_controller(self, responses, timeout=10.0, *, session=None):
        requests = []

        def transport(settings, body, timeout_s, on_delta=None):
            requests.append(dict(body, messages=list(body["messages"])))
            index = min(len(requests) - 1, len(responses) - 1)
            item = responses[index]
            return item(settings, body) if callable(item) else item

        controller = self.ar.controller(session.id if session is not None else None)
        if session is None:
            controller.session.work_mode = "authoring"
        controller.transport = transport
        result = controller.send("hi", wait=False)
        self.assertTrue(result.get("ok"), result)
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            controller.tick()
            if str(controller.state) in ("idle", "error"):
                break
            time.sleep(0.01)
        return controller, requests

    def test_invalid_arguments_fed_back_and_retry_succeeds_same_turn(self):
        project_id = "qa23.retry_probe"
        manifest = probe_manifest(project_id)
        invalid = call("c1", "write_project_file", {"project_id": project_id, "path": "plugin.json"})
        valid = call("c2", "write_project_file", {
            "project_id": project_id,
            "path": "plugin.json",
            "content": json.dumps(manifest, ensure_ascii=False),
            "baseline": "",
            "request_id": "req-1",
        })
        chk = call("chk-1", "check_requirements", {
            "scope_version": 1, "goal": "写入 plugin.json",
            "completion_basis": "文件写入成功", "key_choices": [], "ready": True,
        })
        controller, requests = self.run_controller([
            reply("", calls=[chk, invalid], finish="tool_calls"),
            reply("", calls=[valid], finish="tool_calls"),
            reply("已完成。"),
        ])
        self.assertEqual(str(controller.state), "idle")
        self.assertEqual(controller.last_error, "")
        self.assertEqual(len(requests), 3)
        tools = [entry for entry in controller.session.entries if entry.get("kind") == "tool"]
        self.assertEqual([entry["name"] for entry in tools], ["write_project_file", "write_project_file"])
        self.assertFalse(tools[0]["result"]["ok"])
        self.assertEqual(tools[0]["result"]["error_code"], "invalid_arguments")
        self.assertEqual(tools[0]["result"]["reason"], "missing_field")
        self.assertIn("next_action", tools[0]["result"])
        self.assertTrue(tools[1]["result"]["ok"], tools[1]["result"])
        self.assertTrue((self.ar.projects.project_dir(project_id) / "plugin.json").is_file())
        retry_request = requests[1]["messages"]
        tool_messages = [m for m in retry_request if m.get("role") == "tool" and m.get("tool_call_id") != "chk-1"]
        self.assertEqual(len(tool_messages), 1)
        receipt = json.loads(tool_messages[0]["content"])
        self.assertEqual(receipt["error_code"], "invalid_arguments")
        self.assertIn("next_action", receipt)
        # 校验失败的调用绝不以原始半截参数执行：首个请求没有创建工程内容。
        self.assertFalse(tools[0]["result"].get("ok"))
        self.assertEqual(tools[0]["result"].get("executed"), False)

    def test_truncated_tool_call_continuation_in_controller_loop(self):
        complete = call("c1", "list_projects", {})
        partial = call("c2", "list_projects", raw='{"unfinished": ')
        controller, requests = self.run_controller([
            reply("先说明", calls=[complete, partial], finish="length"),
            reply("已完成。"),
        ])
        self.assertEqual(str(controller.state), "idle")
        self.assertEqual(controller.last_error, "")
        self.assertEqual(len(requests), 2)
        tools = [entry for entry in controller.session.entries if entry.get("kind") == "tool"]
        self.assertEqual([entry["name"] for entry in tools], ["list_projects"])
        self.assertTrue(tools[0]["result"]["ok"])
        second_messages = requests[1]["messages"]
        assistant_messages = [m for m in second_messages
                              if m.get("role") == "assistant" and m.get("tool_calls")]
        self.assertEqual([item["id"] for item in assistant_messages[-1]["tool_calls"]], ["c1"])
        self.assertTrue(any(m.get("content") == CONTINUATION_PROMPT for m in second_messages))
        self.assertTrue(any(m.get("role") == "tool" and m.get("tool_call_id") == "c1" for m in second_messages))

    def test_consecutive_validation_failures_stop_after_limit(self):
        project_id = "qa23.limit_probe"
        bad = reply("", calls=[call("c", "write_project_file", {"project_id": project_id})],
                    finish="tool_calls")
        responses = [bad for _ in range(MAX_VALIDATION_FAILURES + 1)] + [reply("不会到达")]
        controller, requests = self.run_controller(responses)
        self.assertEqual(str(controller.state), "error")
        self.assertEqual(controller.last_error, "invalid_arguments")
        self.assertEqual(len(requests), MAX_VALIDATION_FAILURES + 1)
        notices = [entry for entry in controller.session.entries if entry.get("kind") == "notice"]
        self.assertTrue(notices)
        self.assertIn(str(MAX_VALIDATION_FAILURES), notices[-1].get("text", ""))
        self.assertFalse(self.ar.projects.project_dir(project_id).exists())

    def test_invalid_receipt_gets_project_tracked_in_same_turn(self):
        project_id = "qa23.tracked_probe"
        manifest = probe_manifest(project_id)
        write = call("c1", "write_project_file", {
            "project_id": project_id,
            "path": "plugin.json",
            "content": json.dumps(manifest, ensure_ascii=False),
            "baseline": "",
            "request_id": "req-track-1",
        })
        bad = call("c2", "test_plugin_interaction", {})
        chk_track = call("chk-track", "check_requirements", {
            "scope_version": 1, "goal": "创建并测试插件工程",
            "completion_basis": "文件写入且测试参数校验回执正确", "key_choices": [], "ready": True,
        })
        controller, requests = self.run_controller([
            reply("", calls=[chk_track, write], finish="tool_calls"),
            reply("", calls=[bad], finish="tool_calls"),
            reply("已完成。"),
        ])
        self.assertEqual(str(controller.state), "idle")
        self.assertEqual(controller.last_error, "")
        self.assertEqual(len(requests), 3)
        tool_messages = [message for message in requests[2]["messages"]
                         if message.get("role") == "tool" and message.get("tool_call_id") != "chk-track"]
        self.assertEqual(len(tool_messages), 2)
        receipt = json.loads(tool_messages[1]["content"])
        self.assertEqual(receipt["error_code"], "invalid_arguments")
        self.assertEqual(receipt["required_fields"], ["project_id"])
        self.assertIn("project_id", receipt["field_types"])
        self.assertIn("string", receipt["field_types"]["project_id"])
        self.assertIn("timeout", receipt["field_types"])
        self.assertEqual(receipt["current_project_id"], project_id)
        self.assertIn("把 project_id 设为该值", receipt["next_action"])
        self.assertEqual(receipt.get("executed"), False)
        tools = [entry for entry in controller.session.entries if entry.get("kind") == "tool"]
        self.assertEqual([entry["name"] for entry in tools],
                         ["write_project_file", "test_plugin_interaction"])
        self.assertTrue(tools[0]["result"]["ok"])
        self.assertFalse(tools[1]["result"]["ok"])
        self.assertEqual(tools[1]["result"]["error_code"], "invalid_arguments")

    def test_invalid_receipt_does_not_leak_other_session_project(self):
        other = self.ar.create_session("Other", work_mode="authoring", activate=True, persist=False)
        other.project_id = "qa23.other_session_project"
        current = self.ar.create_session("Current", work_mode="authoring", activate=True, persist=False)
        bad = call("c1", "test_plugin_interaction", {})
        controller, requests = self.run_controller(
            [reply("", calls=[bad], finish="tool_calls"), reply("未执行。")],
            session=current,
        )
        self.assertEqual(str(controller.state), "idle")
        self.assertEqual(len(requests), 2)
        tool_messages = [message for message in requests[1]["messages"]
                         if message.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        receipt = json.loads(tool_messages[0]["content"])
        self.assertEqual(receipt["error_code"], "invalid_arguments")
        self.assertEqual(receipt["required_fields"], ["project_id"])
        self.assertNotIn("current_project_id", receipt)
        self.assertNotIn("把 project_id 设为该值", receipt["next_action"])
        self.assertNotIn("qa23.other_session_project", json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
