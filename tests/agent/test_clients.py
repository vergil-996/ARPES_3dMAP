import json
import unittest
from unittest.mock import Mock, patch

from bandscope.agent.deepseek import (
    DEFAULT_CONTEXT, OUTPUT_TOKENS, SUMMARY_INSTRUCTION, SUMMARY_PREFIX, Settings, Turn, list_models, stream,
)
from bandscope.agent.mcp import Protocol
from bandscope.agent.recovery import fingerprint
from bandscope.agent.sessions import clean_history, tool_entry
from bandscope.agent.tools import TOOLS, Rejected, failure


def tool_call():
    return {"choices": [{"message": {"role": "assistant", "reasoning_content": "fixture",
                "tool_calls": [{"id": "1", "function": {"name": "get_workspace",
                                                        "arguments": "{}"}}]}}]}


def echo(config, body, timeout, on_delta):
    return body


def answer(text, **usage):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": usage}


class _Response:
    status = 200

    def __init__(self, lines=(), payload=b"{}"):
        self.lines = lines
        self.payload = payload

    def __iter__(self):
        return iter(self.lines)

    def read(self, size=-1):
        return self.payload


class DeepSeekTests(unittest.TestCase):
    def test_settings_not_in_request_body(self):
        settings = Settings("fixture-only-token")
        turn = Turn(settings, TOOLS, "hello")
        reply = turn.request(transport=echo)
        self.assertNotIn(settings.key, repr(settings) + str(reply))
        self.assertEqual((reply["model"], reply["reasoning_effort"]), ("deepseek-flash", "max"))
        self.assertEqual(reply["thinking"]["type"], "enabled")
        turn.receive(tool_call())
        session = Mock()
        session.call.return_value = {"ok": True}
        turn.execute_next(session)
        followup = turn.request(transport=echo)
        self.assertEqual(followup["messages"][-2]["reasoning_content"], "fixture")
        self.assertEqual(followup["messages"][-1]["role"], "tool")
        self.assertEqual(turn.receive({"choices": [{"message": {"content": "hi"}}]}), "hi")

    def test_effort_levels(self):
        for effort, thinking in (("off", "disabled"), ("low", "enabled"), ("medium", "enabled"),
                                 ("high", "enabled"), ("xhigh", "enabled"), ("max", "enabled")):
            body = Turn(Settings("test"), {}, "hello", effort=effort).request(transport=echo)
            self.assertEqual(body["thinking"]["type"], thinking)
            self.assertEqual(body.get("reasoning_effort"), None if effort == "off" else effort)
        local = Turn(Settings("", "http://localhost:8211"), {}, "hello", effort="low").request(transport=echo)
        self.assertNotIn("thinking", local)

    def test_stream_assembles_reply(self):
        lines = [
            b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"1",'
            b'"function":{"name":"get_workspace","arguments":"{"}}]}}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"}"}}]}}]}\n',
            b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}],'
            b'"usage":{"total_tokens":7}}\n',
            b"data: [DONE]\n",
        ]
        deltas = []
        with patch("http.client.HTTPSConnection") as connect:
            connect.return_value.getresponse.return_value = _Response(lines)
            reply = stream(Settings("test"), {}, 1, lambda *args: deltas.append(args))
        message = reply["choices"][0]["message"]
        self.assertEqual(message["tool_calls"][0]["function"], {"name": "get_workspace", "arguments": "{}"})
        self.assertEqual((message["content"], message["reasoning_content"]), ("hi", "think"))
        self.assertEqual((reply["usage"]["total_tokens"], reply["choices"][0]["finish_reason"]), (7, "stop"))
        self.assertEqual(deltas, [("reasoning_content", "think"), ("content", "hi")])
        method, path, body = connect.return_value.request.call_args[0][:3]
        self.assertEqual((method, path), ("POST", "/chat/completions"))
        self.assertTrue(json.loads(body)["stream"])

    def test_stream_without_delta_callback(self):
        lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n', b"data: [DONE]\n"]
        with patch("http.client.HTTPSConnection") as connect:
            connect.return_value.getresponse.return_value = _Response(lines)
            reply = stream(Settings("test"), {}, 1)
        self.assertEqual(reply["choices"][0]["message"]["content"], "hi")

    def test_stream_over_local_http(self):
        import http.server
        import threading

        chunks = [
            b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}],'
            b'"usage":{"total_tokens":5}}\n\n',
            b"data: [DONE]\n\n",
        ]

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        deltas = []
        reply = stream(Settings("", f"http://127.0.0.1:{server.server_port}"), {"messages": []}, 5,
                       lambda *args: deltas.append(args))
        message = reply["choices"][0]["message"]
        self.assertEqual((message["content"], message["reasoning_content"]), ("hi", "think"))
        self.assertEqual(reply["usage"]["total_tokens"], 5)
        self.assertEqual(deltas, [("reasoning_content", "think"), ("content", "hi")])

    def test_list_models(self):
        payload = json.dumps({"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"},
                                       {"object": "model"}]}).encode()
        with patch("http.client.HTTPSConnection") as connect:
            connect.return_value.getresponse.return_value = _Response(payload=payload)
            ids = list_models("test", "https://api.deepseek.com")
        self.assertEqual(ids, ["deepseek-flash", "deepseek-v4-pro"])
        self.assertEqual(connect.return_value.request.call_args[0][:2], ("GET", "/models"))

    def test_no_redirect_or_echoed_error(self):
        with patch("http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 307
            with self.assertRaisesRegex(Rejected, "HTTP 307"):
                stream(Settings("test"), {}, 1, lambda *args: None)
            connect.assert_called_once()
            response.read.assert_not_called()
            connect.return_value.close.assert_called_once()

    def test_invalid_service_and_limits(self):
        for endpoint in ["http://somewhere.invalid", "https://user:x@localhost", "file:///tmp"]:
            with self.assertRaises(Rejected):
                Settings("test", endpoint).url()
        for opts in [dict(steps=-1), dict(seconds=-1), dict(budget=-1), dict(context=1000),
                     dict(context=99_000_000)]:
            with self.assertRaisesRegex(Rejected, "invalid_limits"):
                Turn(Settings("test"), TOOLS, "test", **opts).request(Mock())
        unlimited = Turn(Settings("test"), {}, "test", seconds=0)
        self.assertIsNone(unlimited.deadline)
        turn = Turn(Settings("", "http://localhost:8211"), {}, "test")
        self.assertNotIn("tools", turn.request(transport=echo))
        with self.assertRaises(Rejected):
            turn.receive(tool_call())

    def test_no_step_or_token_limit_by_default(self):
        turn = Turn(Settings("test"), {}, "hello")
        for _ in range(40):
            turn.request(transport=echo)
        self.assertIsNone(turn.remaining)
        self.assertIsNone(turn.budget)
        self.assertEqual(turn.receive(answer("hi", total_tokens=10_000_000)), "hi")
        turn.request(transport=echo)

    def test_explicit_limits_still_stop_the_turn(self):
        limited = Turn(Settings("test"), {}, "hello", steps=2)
        limited.request(transport=echo)
        limited.request(transport=echo)
        with self.assertRaisesRegex(Rejected, "step_limit"):
            limited.request(transport=echo)
        budget = Turn(Settings("test"), {}, "hello", budget=10)
        with self.assertRaisesRegex(Rejected, "budget_exceeded"):
            budget.receive(answer("hi", total_tokens=10))
        tight = Turn(Settings("test"), {}, "hello", budget=300)
        self.assertEqual(tight.request(transport=echo)["max_tokens"], 300)

    def test_usage_sets_context_size_and_output_room(self):
        turn = Turn(Settings("test"), {}, "hello", context=100_000)
        self.assertEqual(turn.request(transport=echo)["max_tokens"], OUTPUT_TOKENS)
        turn.receive(answer("hi", prompt_tokens=900, completion_tokens=20, total_tokens=920))
        self.assertEqual((turn.used, turn.tokens), (920, 920))
        turn.used = 99_990
        with self.assertRaisesRegex(Rejected, "context_exceeded"):
            turn.request(transport=echo)

    def test_compaction_summarizes_older_messages(self):
        history = [{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "旧回答"}]
        bodies = []

        def transport(settings, body, timeout, on_delta):
            bodies.append(json.loads(json.dumps(body)))
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                return {"choices": [{"message": {"content": "摘要内容"}}], "usage": {"total_tokens": 5}}
            return answer("新回答", prompt_tokens=10, completion_tokens=2, total_tokens=12)

        events = []
        turn = Turn(Settings("test"), {}, "新问题" * 2000, history=history, context=8000,
                    on_compact=lambda *event: events.append(event))
        turn.messages.insert(len(turn.messages) - 1, {"role": "user", "content": "填充" * 8000})
        self.assertEqual(turn.receive(turn.request(transport=transport)), "新回答")
        self.assertEqual(events, [(3, True)])
        self.assertEqual([m["content"] for m in bodies[0]["messages"][1:]], ["旧问题", "旧回答", "填充" * 8000,
                                                                           "请把以上历史压缩成摘要。"])
        self.assertNotIn("tools", bodies[0])
        sent = bodies[1]["messages"]
        self.assertEqual(sent[1]["content"], SUMMARY_PREFIX + "\n摘要内容")
        self.assertEqual(sent[-1]["content"], "新问题" * 2000)
        self.assertEqual(len(sent), 3)
        self.assertEqual(turn.tokens, 17)

    def test_compaction_drops_whole_tool_groups_from_the_current_turn(self):
        turn = Turn(Settings("test"), {}, "问题", context=8000)
        for call_id in ("1", "2"):
            turn.messages += [
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function",
                     "function": {"name": "get_workspace", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": call_id, "content": "结果" * 3000},
            ]
        turn.request(transport=echo)
        self.assertEqual([m["role"] for m in turn.messages],
                         ["system", "user", "user", "assistant", "tool"])
        self.assertEqual(turn.messages[-1]["tool_call_id"], "2")

    def test_compaction_falls_back_when_summary_fails(self):
        bodies = []

        def transport(settings, body, timeout, on_delta):
            bodies.append(json.loads(json.dumps(body)))
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                raise Rejected("HTTP 500")
            return answer("ok")

        events = []
        turn = Turn(Settings("test"), {}, "新问题" * 2000, context=8000,
                    history=[{"role": "user", "content": "旧" * 9000}],
                    on_compact=lambda *event: events.append(event))
        self.assertEqual(turn.receive(turn.request(transport=transport)), "ok")
        self.assertEqual(events, [(1, False)])
        self.assertIn("已省略", bodies[1]["messages"][1]["content"])
        self.assertEqual(bodies[1]["messages"][-1]["content"], "新问题" * 2000)

    def test_compaction_drops_oversized_current_turn_but_keeps_the_question(self):
        def transport(settings, body, timeout, on_delta):
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                return {"choices": [{"message": {"content": "摘要"}}]}
            return answer("ok")

        turn = Turn(Settings("test"), {}, "问题", context=8000)
        turn.messages += [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "结果" * 9000},
        ]
        turn.request(transport=transport)
        self.assertEqual([m["role"] for m in turn.messages], ["system", "user", "user"])
        self.assertEqual(turn.messages[-1]["content"], "问题")

    def test_question_larger_than_the_window_is_rejected(self):
        turn = Turn(Settings("test"), {}, "问题" * 9000, context=8000)
        with self.assertRaisesRegex(Rejected, "context_exceeded"):
            turn.request(transport=echo)

    def test_invalid_arguments(self):
        for args in [{"code": "example"}, {"source_id": "abc"}]:
            with self.assertRaises(Rejected):
                TOOLS["get_workspace"].validate(args)
        base = dict(source_id="s", page_id="p", request_id="i", revision="r")
        for extra in [dict(register=1), dict(selection_ids=["1", "1"]), dict(selection_ids=[{}])]:
            with self.assertRaises(Rejected):
                TOOLS["run_selection_edc"].validate(base | extra)


class MCPTests(unittest.TestCase):
    def test_no_tools_until_approved_and_initialized(self):
        session = Mock(active=True)
        session.available.return_value = {"get_workspace": TOOLS["get_workspace"]}
        session.call.return_value = {"ok": True, "sources": []}
        pair = Mock(side_effect=[None, session])
        server = Protocol(pair, Mock())

        def call(method, **params):
            return server.receive(dict(jsonrpc="2.0", id=4, method=method, params=params))

        self.assertIn("error", call("tools/list"))
        self.assertIn("error", call("initialize", clientInfo={}))
        self.assertIn("result", call("initialize", clientInfo={}))
        self.assertIn("error", call("tools/list"))
        self.assertIsNone(server.receive(dict(jsonrpc="2.0", method="notifications/initialized")))
        self.assertEqual(len(call("tools/list")["result"]["tools"]), 1)
        self.assertIn("error", call("tools/call", name="export_1d"))
        payload = call("tools/call", name="get_workspace")["result"]["content"][0]["text"]
        self.assertTrue(json.loads(payload)["ok"])
        session.active = False
        self.assertIn("error", call("tools/list"))


class TurnObservationTests(unittest.TestCase):
    """What a finished turn reports for the session record; no request changes because of it."""

    def test_report_describes_the_turn_without_secrets(self):
        turn = Turn(Settings("fixture-only-token"), TOOLS, "hello", effort="high", steps=5, budget=1000)
        turn.request(transport=echo)
        self.assertEqual(turn.receive(answer("hi", prompt_tokens=900, completion_tokens=20, total_tokens=920)), "hi")
        report = turn.report()
        self.assertEqual((report["model"], report["endpoint_host"], report["effort"]),
                         ("deepseek-flash", "api.deepseek.com", "high"))
        self.assertEqual(report["prompt_fingerprint"], fingerprint(turn.instruction)[:16])
        self.assertEqual(report["tools"], sorted(TOOLS))
        self.assertEqual((report["steps_limit"], report["budget"], report["context_window"]),
                         (5, 1000, DEFAULT_CONTEXT))
        self.assertEqual(len(report["requests"]), 1)
        request = report["requests"][0]
        self.assertEqual((request["prompt_tokens"], request["completion_tokens"], request["total_tokens"],
                          request["finish_reason"], request["tool_calls"], request["images"], request["error"]),
                         (900, 20, 920, "stop", 0, 0, ""))
        self.assertGreaterEqual(request["ended"], request["started"])
        self.assertNotIn("fixture-only-token", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("fixture-only-token", turn.instruction)

    def test_failed_request_keeps_its_code_and_is_recorded(self):
        turn = Turn(Settings("test"), {}, "hello", steps=1)
        turn.request(transport=echo)
        with self.assertRaisesRegex(Rejected, "step_limit"):
            turn.request(transport=echo)
        self.assertEqual([item["error"] for item in turn.requests], ["", "step_limit"])

    def test_truncated_reply_records_its_finish_reason(self):
        turn = Turn(Settings("test"), {}, "hello")
        turn.request(transport=echo)
        with self.assertRaisesRegex(Rejected, "incomplete_response"):
            turn.receive({"choices": [{"message": {"content": "…"}, "finish_reason": "length"}]})
        self.assertEqual((turn.requests[-1]["error"], turn.requests[-1]["finish_reason"]),
                         ("incomplete_response", "length"))

    def test_reply_without_a_request_is_not_recorded(self):
        turn = Turn(Settings("test"), {}, "hello")
        self.assertEqual(turn.receive(answer("hi")), "hi")
        self.assertEqual(turn.requests, [])

    def test_compaction_is_observed(self):
        def transport(settings, body, timeout, on_delta):
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                return {"choices": [{"message": {"content": "摘要内容"}}], "usage": {"total_tokens": 5}}
            return answer("新回答", prompt_tokens=10, completion_tokens=2, total_tokens=12)

        turn = Turn(Settings("test"), {}, "新问题" * 2000, context=8000,
                    history=[{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "旧回答"}])
        turn.messages.insert(len(turn.messages) - 1, {"role": "user", "content": "填充" * 8000})
        self.assertEqual(turn.receive(turn.request(transport=transport)), "新回答")
        report = turn.report()
        self.assertEqual(len(report["requests"]), 1)
        self.assertEqual([(item["replaced"], item["summarized"], item["summary_tokens"])
                          for item in report["compactions"]], [(3, True, 5)])
        self.assertEqual(report["tokens"], 17)

    def test_last_call_id_and_failed_arguments_stay_out_of_the_record(self):
        turn = Turn(Settings("fixture"), TOOLS, "继续")
        session = Mock()
        session.call.side_effect = [dict(ok=True, sources=[]),
                                    failure("stale_target", field="page_id", reason="unverified_target")]
        turn.receive({"choices": [{"message": {"role": "assistant", "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
            {"id": "call_b", "type": "function", "function": {"name": "describe_page", "arguments": json.dumps(
                {"source_id": "secret-source", "page_id": "p"})}}]}}]})
        self.assertEqual(turn.last_call_id, "")
        self.assertEqual(turn.execute_next(session)[2]["ok"], True)
        self.assertEqual(turn.last_call_id, "call_a")
        name, args, result = turn.execute_next(session)
        self.assertEqual((turn.last_call_id, name, args, result["error_code"]),
                         ("call_b", "describe_page", {}, "stale_target"))
        history = json.dumps(clean_history(turn.messages[1:]), ensure_ascii=False)
        self.assertNotIn("secret-source", history)
        entry = tool_entry(name, args, result, call_id=turn.last_call_id, turn=0)
        self.assertEqual((entry["args"], entry["call_id"], entry["turn"]), ({}, "call_b", 0))
        self.assertNotIn("secret-source", json.dumps(entry, ensure_ascii=False))
