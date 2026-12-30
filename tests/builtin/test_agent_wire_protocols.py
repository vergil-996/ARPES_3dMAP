"""Synthetic HTTP checks for the Agent's native Messages and Responses adapters."""
from __future__ import annotations

import io
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from bandscope.builtin.agent.deepseek import (
    Settings, Turn, build_request_body, list_models, prepare_transport_body, stream,
)
from bandscope.builtin.agent.jobs import CancelToken
from bandscope.builtin.agent.model_capabilities import ModelCapabilities
from bandscope.builtin.agent.sessions import clean_history
from bandscope.builtin.agent.tools import Rejected, TOOLS

RESPONSES = "openai-responses"
MESSAGES = "anthropic-messages"
SETTINGS = Settings("synthetic", "https://example.invalid/gateway/v1/", "model-id",
                    capabilities=ModelCapabilities(response_mode="json"), api=MESSAGES)
REQUEST = {"model": "model-id", "messages": [{"role": "user", "content": "测试"}], "max_tokens": 4096}


def _http(data, status=200):
    if isinstance(data, list):
        data = b"".join(b"data: " + json.dumps(item).encode() + b"\n\n" for item in data)
    elif not isinstance(data, bytes):
        data = json.dumps(data).encode()
    response = io.BytesIO(data)
    response.status = status
    connection = Mock()
    connection.getresponse.return_value = response
    return connection


def _body(conn):
    return json.loads(conn.request.call_args.args[2])


def _sse(api):
    return replace(SETTINGS, api=api, capabilities=ModelCapabilities())


class AgentWireProtocols(unittest.TestCase):
    def test_model_listing_uses_same_auth_and_preserves_base_prefix(self):
        for api, base, path in (
            (MESSAGES, "/proxy", "/proxy/v1/models"),
            (MESSAGES, "/proxy/v1/", "/proxy/v1/models"),
            (RESPONSES, "/gateway/v1", "/gateway/v1/models"),
            ("openai-completions", "/v4", "/v4/models"),
        ):
            with self.subTest(api=api, base=base):
                conn = _http({"data": [{"id": "a"}, {"id": "b"}]})
                with patch("http.client.HTTPSConnection", return_value=conn):
                    self.assertEqual(list_models("test", "https://example.invalid" + base, api=api), ["a", "b"])
                self.assertEqual(conn.request.call_args.args, ("GET", path))
                self.assert_auth(conn.request.call_args.kwargs["headers"], api, "test")
                conn.close.assert_called_once()

    def assert_auth(self, headers, api, key="synthetic"):
        if api == MESSAGES:
            self.assertEqual(headers["x-api-key"], key)
            self.assertEqual(headers["anthropic-version"], "2023-06-01")
            self.assertNotIn("Authorization", headers)
        else:
            self.assertEqual(headers["Authorization"], "Bearer " + key)
            self.assertNotIn("x-api-key", headers)

    def test_invalid_protocol_fails_before_network_and_scope_isolated(self):
        with patch("http.client.HTTPSConnection") as connect:
            with self.assertRaises(Rejected):
                stream(replace(SETTINGS, api="unknown"), REQUEST, 30)
            with self.assertRaises(Rejected):
                list_models("key", SETTINGS.endpoint, api="unknown")
            connect.assert_not_called()
        self.assertNotEqual(SETTINGS.recipient_identity(), replace(SETTINGS, api=RESPONSES).recipient_identity())

    def test_json_tool_round_trip_private_reasoning_and_usage(self):
        for api in (RESPONSES, MESSAGES):
            with self.subTest(api=api):
                anthropic = api == MESSAGES
                if anthropic:
                    answer = {"stop_reason": "tool_use", "content": [
                        {"type": "thinking", "thinking": "summary", "signature": "private-status"},
                        {"type": "tool_use", "id": "call-a", "name": "get_workspace", "input": {}},
                        {"type": "tool_use", "id": "call-b", "name": "get_workspace", "input": {}},
                    ], "usage": {"input_tokens": 4, "cache_read_input_tokens": 5,
                                 "cache_creation_input_tokens": 1, "output_tokens": 2}}
                    done = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done"}]}
                else:
                    answer = {"status": "completed", "output": [
                        {"type": "reasoning", "encrypted_content": "private-status", "summary": []},
                        {"type": "function_call", "call_id": "call-a", "id": "fc_1",
                         "name": "get_workspace", "arguments": "{}"},
                        {"type": "function_call", "call_id": "call-b", "id": "fc_2",
                         "name": "get_workspace", "arguments": "{}"},
                    ], "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}
                    done = {"status": "completed", "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "Done"}]},
                    ]}
                turn = Turn(replace(SETTINGS, api=api), {"get_workspace": TOOLS["get_workspace"]}, "Inspect")
                first, second = _http(answer), _http(done)
                with patch("http.client.HTTPSConnection", side_effect=[first, second]):
                    self.assertIsNone(turn.receive(turn.request()))
                    self.assertEqual(turn.tokens, 12)
                    batch = turn.hold_batch()
                    self.assertEqual([x[0] for x in batch], ["call-a", "call-b"])
                    for call_id, name, args in batch:
                        turn.settle(call_id, name, args, {"ok": True, "value": 1})
                    self.assertEqual(turn.receive(turn.request()), "Done")
                self.assert_auth(first.request.call_args.args[3], api)
                self.assertEqual(first.request.call_args.args[:2],
                                 ("POST", "/gateway/v1/" + ("messages" if anthropic else "responses")))
                req = _body(second)
                self.assertFalse(req["stream"])
                self.assertNotIn("stream_options", req)
                self.assertIn("private-status", json.dumps(req))
                self.assertNotIn("private-status", json.dumps(clean_history(turn.messages)))
                if anthropic:
                    self.assertIn("input_schema", req["tools"][0])
                    self.assertTrue(req["system"])
                    self.assertGreater(req["max_tokens"], 0)
                    self.assertEqual(req["messages"][-1]["role"], "user")
                    self.assertEqual([i["tool_use_id"] for i in req["messages"][-1]["content"]],
                                     ["call-a", "call-b"])
                else:
                    self.assertFalse(req["store"])
                    self.assertFalse(req["tools"][0]["strict"])
                    self.assertTrue(req["instructions"])
                    self.assertGreater(req["max_output_tokens"], 0)
                    self.assertEqual([i["call_id"] for i in req["input"] if i.get("type") == "function_call_output"],
                                     ["call-a", "call-b"])

    def test_capability_filter_and_image_translation(self):
        parts = [{"type": "text", "text": "observation"},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]
        for api in (RESPONSES, MESSAGES):
            caps = ModelCapabilities(vision=True, tool_calling=False, reasoning_format="effort",
                                     effort_levels=("high",), output_field="max_completion_tokens")
            settings = replace(SETTINGS, api=api, capabilities=caps)
            messages = [{"role": "user", "content": parts}]
            payload = build_request_body(settings, messages, 300, effort="high")
            body = prepare_transport_body(settings, dict(payload, tools=[{}]))
            self.assertNotIn("tools", body)
            self.assertNotIn("stream_options", body)
            self.assertNotIn("max_completion_tokens", body)
            self.assertNotIn("reasoning_effort", body)
            if api == MESSAGES:
                self.assertEqual(body["messages"][0]["content"][1]["source"]["data"], "YQ==")
                self.assertEqual(body["output_config"]["effort"], "high")
            else:
                self.assertEqual(body["input"][0]["content"][1]["image_url"], parts[1]["image_url"]["url"])
                self.assertEqual(body["reasoning"]["effort"], "high")

    def test_messages_keep_batch_receipts_before_user_observation(self):
        calls = [{"id": key, "type": "function", "function": {"name": "preview", "arguments": "{}"}}
                 for key in ("a", "b")]
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
        user = {"role": "user", "content": "测量"}
        messages = [
            user, {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "tool", "tool_call_id": "a", "content": "first"},
            {"role": "tool", "tool_call_id": "b", "content": "second"},
            {"role": "user", "content": [{"type": "text", "text": "来自工具"}, image]},
        ]
        body = prepare_transport_body(SETTINGS, dict(REQUEST, messages=messages))
        self.assertEqual([m["role"] for m in body["messages"]], ["user", "assistant", "user"])
        parts = body["messages"][-1]["content"]
        self.assertEqual([part["type"] for part in parts], ["tool_result", "tool_result", "text", "image"])
        self.assertEqual(user["content"], "测量")
        for invalid in ([user, messages[2]], messages[:3]):
            with self.assertRaises(Rejected) as err:
                prepare_transport_body(SETTINGS, dict(REQUEST, messages=invalid))
            self.assertEqual(err.exception.code, "unpaired_calls")

    def test_chat_preserves_current_tool_reasoning_for_kimi_glm_only_on_official_endpoints(self):
        for base, expected in (
            ("https://api.moonshot.cn/v1/", True), ("https://open.bigmodel.cn/api/paas/v4", True),
            ("https://api.moonshot.cn.example.invalid/v1", False),
        ):
            with self.subTest(base=base):
                turn = Turn(Settings("demo", base, "model"), {"get_workspace": TOOLS["get_workspace"]}, "工作区")
                reply = {"role": "assistant", "content": "", "reasoning_content": "current", "tool_calls": [
                    {"id": "c", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
                ]}
                turn.receive({"choices": [{"message": reply, "finish_reason": "tool_calls"}]})
                turn.settle(*turn.hold_batch()[0], {"ok": True})
                outbound = turn._outbound_messages(turn.settings)
                self.assertEqual("reasoning_content" in outbound[-2], expected)
                self.assertNotIn("reasoning_content", json.dumps(clean_history(turn.messages)))

    def test_messages_stream_handles_splits_signatures_and_tool_receipts(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 17}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "计划"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "signed"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "分析"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2,
             "content_block": {"type": "tool_use", "id": "call1", "name": "action", "input": {}}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"n":'}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '5}'}},
            {"type": "content_block_stop", "index": 2},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 6}},
            {"type": "message_stop"},
        ]
        deltas = []
        with patch("http.client.HTTPSConnection", return_value=_http(events)):
            reply = stream(_sse(MESSAGES), REQUEST, 20, lambda *a: deltas.append(a))
        self.assertEqual(deltas, [("reasoning_content", "计划"), ("content", "分析")])
        self.assertEqual(reply["usage"], {"prompt_tokens": 17, "completion_tokens": 6})
        msg = reply["choices"][0]["message"]
        self.assertEqual(msg["_wire_reasoning"][0]["signature"], "signed")
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]), {"n": 5})
        for bad in (events[:-1], events[:11] + events[12:]):
            with patch("http.client.HTTPSConnection", return_value=_http(bad)), self.assertRaises(Rejected):
                stream(_sse(MESSAGES), REQUEST, 20)
        events[-2]["delta"]["stop_reason"] = "max_tokens"
        with patch("http.client.HTTPSConnection", return_value=_http(events[:10] + events[11:])):
            truncated = stream(_sse(MESSAGES), REQUEST, 20)["choices"][0]
            self.assertEqual(truncated["finish_reason"], "length")
            self.assertNotIn("tool_calls", truncated["message"])

    def test_responses_stream_needs_terminal_payload_and_honors_cancellation(self):
        events = [
            {"type": "response.output_text.delta", "delta": "ok"},
            {"type": "response.completed", "response": {"status": "completed", "output": [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
            ]}},
        ]
        delta = Mock()
        with patch("http.client.HTTPSConnection", return_value=_http(events)):
            reply = stream(_sse(RESPONSES), REQUEST, 10, delta)
        self.assertEqual(reply["choices"][0]["message"]["content"], "ok")
        delta.assert_called_once_with("content", "ok")
        for bad in (events[:1], [events[0], {"type": "error"}], [{"type": "response.failed"}]):
            with patch("http.client.HTTPSConnection", return_value=_http(bad)), self.assertRaises(Rejected):
                stream(_sse(RESPONSES), REQUEST, 10)
        token = CancelToken()
        with patch("http.client.HTTPSConnection", return_value=_http(events)), self.assertRaises(Rejected) as err:
            stream(_sse(RESPONSES), REQUEST, 10, lambda *_: token.cancel(), cancel_token=token)
        self.assertEqual(err.exception.code, "cancelled")

    def test_native_errors_reject_without_leaking_body_or_accepting_ambiguous_calls(self):
        raw = b'{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"a","name":"f","input":{"x":1,"x":2}}]}'
        for api, conn in (
            (MESSAGES, _http(raw)),
            (MESSAGES, _http({"type": "error", "error": "secret"})),
            (RESPONSES, _http({"status": "failed", "error": "secret"})),
            (RESPONSES, _http({"error": "secret"}, 401)),
            (MESSAGES, _http({"error": "secret"}, 302)),
        ):
            with patch("http.client.HTTPSConnection", return_value=conn), self.assertRaises(Rejected) as caught:
                stream(replace(SETTINGS, api=api), REQUEST, 30)
            self.assertNotIn("secret", repr(caught.exception.details))
            conn.close.assert_called_once()
