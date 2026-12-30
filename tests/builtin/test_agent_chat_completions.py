# -*- coding: utf-8 -*-
"""Phase 3B/3C acceptance tests (G1-G10, R1-R2): protocol conversion, image roles, lifecycle & accounting."""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.builtin.agent import export as agent_export
from bandscope.builtin.agent import prompts
from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.deepseek import (
    Settings,
    Turn,
    build_request_body,
    estimate_tokens,
    extract_usage,
    prepare_transport_body,
    stream,
)
from bandscope.builtin.agent.jobs import CancelToken
from bandscope.builtin.agent.model_capabilities import EFFORT_LEVELS, resolve_capabilities
from bandscope.builtin.agent.sessions import Session, SessionStore
from bandscope.builtin.agent.tools import TOOLS, Rejected, toolset


class _FakeResponse:
    def __init__(self, status: int, body_lines: List[bytes], *, headers: Optional[Dict[str, str]] = None) -> None:
        self.status = status
        self._lines = list(body_lines)
        self._raw = b"".join(self._lines)
        self._pos = 0
        self._headers = dict(headers or {})

    def __iter__(self):
        return iter(self._lines)

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            out = self._raw[self._pos:]
            self._pos = len(self._raw)
            return out
        out = self._raw[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def getheader(self, name: str, default: Any = None) -> Any:
        return self._headers.get(name, default)


class _FakeConnection:
    def __init__(self, response: Any = None, *, connect_error: Optional[Exception] = None,
                 read_error: Optional[Exception] = None, captured: Optional[List[Dict[str, Any]]] = None) -> None:
        self._response = response
        self._connect_error = connect_error
        self._read_error = read_error
        self.captured = captured if captured is not None else []
        self.closed = False

    def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error

    def request(self, method: str, path: str, body: Any = None, headers: Optional[Dict[str, str]] = None) -> None:
        parsed_body = json.loads(body.decode("utf-8")) if isinstance(body, (bytes, bytearray)) else body
        self.captured.append({
            "method": method,
            "path": path,
            "headers": dict(headers or {}),
            "body": parsed_body,
        })

    def getresponse(self):
        if self._read_error is not None:
            raise self._read_error
        return self._response

    def close(self) -> None:
        self.closed = True


class _FakeImageSession:
    def __init__(self, images: Dict[str, bytes], *, owner: str = "agent", session_id: str = "s1") -> None:
        self._images = dict(images)
        self._owner = owner
        self._session_id = session_id
        self.taken: List[str] = []

    def call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "observe_plot":
            iid = args.get("mock_image_id", "img-1")
            return {"ok": True, "image_id": iid, "bytes": len(self._images.get(iid, b""))}
        if name == "measure":
            return {"ok": True, "result_id": "res-1", "operation": "stats", "measured": {"mean": 1.0}, "evidence": {}}
        if name == "preview":
            if args.get("image"):
                return {"ok": True, "result_id": args["result_id"], "image_id": "img-prev", "bytes": 4}
            return {"ok": True, "result_id": args["result_id"], "operation": "stats", "measured": {"mean": 1.0}}
        return {"ok": True}

    def take_image(self, image_id: str) -> Optional[bytes]:
        self.taken.append(image_id)
        return self._images.pop(image_id, None)


class _DictSettings:
    def __init__(self, data: Optional[Dict[str, Any]] = None) -> None:
        self._data = dict(data or {})

    def value(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def setValue(self, key: str, value: Any) -> None:
        self._data[key] = value


class _FakeProviderStore:
    def __init__(self, providers=(), active=None) -> None:
        self.providers = list(providers)
        self.active = active

    def list(self):
        return list(self.providers), self.active

    def get(self, pid: str):
        return next((p for p in self.providers if p.id == pid), None)

    def save(self, provider, *, active=None):
        self.providers = [p for p in self.providers if p.id != provider.id] + [provider]
        if active is not None:
            self.active = active
        elif self.active is None:
            self.active = provider.id

    def set_active(self, pid: str):
        self.active = pid

    def delete(self, pid: str):
        self.providers = [p for p in self.providers if p.id != pid]
        if self.active == pid:
            self.active = self.providers[0].id if self.providers else None


class _MiniRuntime:
    """Minimal isolated runtime for controller lifecycle & token accounting tests."""

    def __init__(self, config: AgentConfig, store: SessionStore) -> None:
        self.config = config
        self.store = store
        self.sessions = store
        self.sessions_store = store
        self._session = Session(title="test")
        self._images: Dict[str, bytes] = {}
        self._plot_refs: Dict[str, Dict[str, Any]] = {}
        self.confirm_callback = None
        self.auth = type("Auth", (), {"level_value": lambda _self: "ask"})()
        self.workspace = None
        self.jobs = None
        self.projects = type("Proj", (), {"summary": lambda _self, _pid: None})()
        self.executed: List[tuple] = []

    def active_session(self):
        return self._session

    def load_session(self, sid: str):
        return self._session if sid == self._session.id else self.store.load(sid)

    def save_session(self, session: Session):
        self.store.save(session)

    def catalog(self):
        return {}

    def session_binding(self, _session):
        return None

    def take_image(self, image_id: str, *, caller_id=None, session_id=None):
        key = str(image_id or "")
        if not key:
            return None
        if caller_id is not None or session_id is not None:
            ref = self._plot_refs.get(key)
            if not isinstance(ref, dict):
                return None
            if caller_id is not None and str(ref.get("caller_id") or "") != str(caller_id):
                return None
            if session_id is not None and str(ref.get("session_id") or "") != str(session_id):
                return None
        return self._images.pop(key, None)

    def execute_tool(self, name: str, args: Dict[str, Any], *, session_id=None, conflict_override=False):
        self.executed.append((name, dict(args), session_id))
        if name == "get_workspace":
            return {"ok": True, "sources": []}
        if name == "observe_plot":
            iid = "img-" + str(len(self.executed))
            self._images[iid] = b"\x89PNG-fake"
            self._plot_refs[iid] = {"image_id": iid, "caller_id": "agent", "session_id": str(session_id or "")}
            return {"ok": True, "image_id": iid, "bytes": 8}
        if name == "preview" and args.get("image"):
            return {"ok": True, "result_id": args.get("result_id"), "image_id": "img-prev", "bytes": 8}
        return {"ok": True}


class ChatCompletionsProtocolTests(unittest.TestCase):
    """G1-G5: wire payloads, SSE/JSON parity, tool/vision gating, and image_role encoding."""

    def test_m4_max_survives_tool_pairing_and_summary_without_prior_chain(self):
        for host in ("api.minimax.cn", "api.minimax.io"):
            settings = Settings("synthetic", f"https://{host}/v1/", "MiniMax-M4")
            caps = settings.resolved_capabilities()
            self.assertTrue(caps.vision)
            self.assertEqual(caps.image_role, "user")
            self.assertEqual(caps.resolve_effort("max"), "max")
            self.assertIsNone(caps.resolve_effort("off"))
            captured = []
            def transport(s, body, timeout, on_delta=None):
                captured.append(prepare_transport_body(s, body))
                if len(captured) == 1:
                    return {"choices":[{"finish_reason":"tool_calls", "message":{
                        "role":"assistant", "content":"", "reasoning_content":"active-marker",
                        "tool_calls":[{"type":"function", "id":"m4-call",
                                       "function":{"name":"get_workspace", "arguments":"{}"}}]}}]}
                return {"choices":[{"finish_reason":"stop",
                                    "message":{"role":"assistant","content":"done"}}]}
            turn = Turn(settings, {"get_workspace":TOOLS["get_workspace"]}, "检查工作区", effort="max",
                        history=[{"role":"assistant","content":"first","reasoning_content":"prior-marker"}])
            self.assertIsNone(turn.receive(turn.request(transport=transport)))
            turn.execute_next(_FakeImageSession({}))
            self.assertEqual(turn.receive(turn.request(transport=transport)), "done")
            turn._summarize(turn.messages[1:], transport)
            self.assertEqual(len(captured), 3)
            for body in captured:
                self.assertEqual(body["model"], "MiniMax-M4")
                self.assertEqual(body["reasoning_effort"], "max")
                self.assertNotIn("thinking", body)
                self.assertNotIn("prior-marker", json.dumps(body))
            self.assertIn("active-marker", json.dumps(captured[1]))
            self.assertNotIn("active-marker", json.dumps(captured[2]))
            self.assertNotIn("tools", captured[2])

    def test_m4_automatic_profile_is_limited_to_known_models_and_hosts(self):
        for endpoint, model in (("https://api.minimax.cn.example.com/v1", "MiniMax-M4"),
                                ("https://api.minimax.cn/v1", "different-model"),
                                ("https://api.minimax.cn/other", "MiniMax-M4")):
            caps = resolve_capabilities("fixture", endpoint, model)
            self.assertEqual(caps.reasoning_format, "omit")
        explicit = resolve_capabilities("fixture", "https://api.minimax.cn/v1", "MiniMax-M4",
                                        {"preset":"generic"})
        self.assertEqual(explicit.reasoning_format, "omit")

    def test_g1_official_deepseek_six_levels_and_reasoning_chain(self):
        caps = resolve_capabilities("p1", "https://api.deepseek.com", "deepseek-flash")
        self.assertTrue(caps.vision)
        settings = Settings("sk-ds-test-123456", "https://api.deepseek.com", "deepseek-flash", capabilities=caps)

        for level in EFFORT_LEVELS:
            body = build_request_body(settings, [{"role": "user", "content": "hi"}], 512, effort=level)
            if level == "off":
                self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertNotIn("reasoning_effort", body)
            else:
                self.assertEqual(body["thinking"], {"type": "enabled"})
                self.assertEqual(body["reasoning_effort"], level)
            self.assertEqual(body["max_tokens"], 512)
            self.assertNotIn("max_completion_tokens", body)

        # Tool continuation preserves reasoning_content within current chain; summary strips it
        turn = Turn(settings, {"get_workspace": TOOLS["get_workspace"]}, "check workspace", effort="high")
        captured_bodies: List[Dict[str, Any]] = []

        def fake_transport(s, body, timeout, on_delta):
            captured_bodies.append(json.loads(json.dumps(body)))
            if len(captured_bodies) == 1:
                return {
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": "private-chain-thought",
                            "tool_calls": [{
                                "id": "call-1",
                                "type": "function",
                                "function": {"name": "get_workspace", "arguments": "{}"},
                            }],
                        },
                    }],
                    "usage": {"total_tokens": 10},
                }
            return {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}],
                "usage": {"total_tokens": 15},
            }

        resp1 = turn.request(transport=fake_transport)
        self.assertIsNone(turn.receive(resp1))
        turn.execute_next(_FakeImageSession({}))
        resp2 = turn.request(transport=fake_transport)
        self.assertEqual(turn.receive(resp2), "done")
        # 2nd request kept reasoning_content in active tool chain
        asst_msgs = [m for m in captured_bodies[1]["messages"] if m["role"] == "assistant"]
        self.assertEqual(asst_msgs[0].get("reasoning_content"), "private-chain-thought")

        # Summary never carries reasoning_content or tools
        sum_bodies: List[Dict[str, Any]] = []
        turn._summarize(turn.messages[1:], lambda s, b, t, d: (
            sum_bodies.append(b) or {"choices": [{"message": {"content": "summary"}}], "usage": {"total_tokens": 5}}
        ))
        self.assertTrue(all("reasoning_content" not in m for m in sum_bodies[0]["messages"]))
        self.assertNotIn("tools", sum_bodies[0])
        self.assertNotIn("thinking", sum_bodies[0])

    def test_g2_gateway_prefix_output_fields_reasoning_and_no_auto_downgrade(self):
        # Strict OpenAI-compatible gateway with prefix path and max_completion_tokens
        caps_oa = resolve_capabilities("p1", "https://gw.example.org/lab-a/v1", "gpt-x", {
            "preset": "openai",
            "fields": {"reasoning_format": "effort", "effort_levels": ["off", "low", "high"], "stream_usage": False},
        })
        s_oa = Settings("sk-gw-12345678", "https://gw.example.org/lab-a/v1", "gpt-x", capabilities=caps_oa)
        body_off = build_request_body(s_oa, [{"role": "user", "content": "hi"}], 256, effort="off")
        self.assertEqual(body_off["max_completion_tokens"], 256)
        self.assertNotIn("max_tokens", body_off)
        self.assertEqual(body_off["reasoning_effort"], "none")
        self.assertNotIn("thinking", body_off)
        # Missing effort preference ("max") omits reasoning_effort entirely (service default)
        body_def = build_request_body(s_oa, [{"role": "user", "content": "hi"}], 256, effort="max")
        self.assertNotIn("reasoning_effort", body_def)
        # Transport strips stream_options when stream_usage=False
        wire_oa = prepare_transport_body(s_oa, dict(body_off, stream_options={"include_usage": True}))
        self.assertTrue(wire_oa["stream"])
        self.assertNotIn("stream_options", wire_oa)

        # Plain JSON mode against prefixed path: path prefix appears exactly once, stream=False, HTTP 400 not echoed/retried
        caps_json = resolve_capabilities("p1", "https://gw.example.org/lab-a/v1", "json-m", {
            "preset": "generic",
            "fields": {"response_mode": "json", "stream_usage": False, "reasoning_format": "omit"},
        })
        s_json = Settings("sk-gw-12345678", "https://gw.example.org/lab-a/v1/", "json-m", capabilities=caps_json)
        captured: List[Dict[str, Any]] = []
        resp = _FakeResponse(200, [json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok-json"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }).encode("utf-8")])
        conn = _FakeConnection(resp, captured=captured)
        with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn, {"Content-Type": "application/json"})):
            out = stream(s_json, {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 300}, 10)
        self.assertEqual(captured[0]["path"], "/lab-a/v1/chat/completions")
        self.assertFalse(captured[0]["body"]["stream"])
        self.assertNotIn("stream_options", captured[0]["body"])
        self.assertEqual(out["choices"][0]["message"]["content"], "ok-json")

        # HTTP 400 does NOT echo raw body and points to capability fields
        err_resp = _FakeResponse(400, [b'{"error":"TOP_SECRET_RAW_ERROR_BODY"}'])
        conn_err = _FakeConnection(err_resp, captured=[])
        with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn_err, {"Content-Type": "application/json"})):
            with self.assertRaises(Rejected) as ctx:
                stream(s_json, {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 300}, 10)
        self.assertEqual(ctx.exception.code, "HTTP 400")
        self.assertNotIn("TOP_SECRET_RAW_ERROR_BODY", str(ctx.exception.details))
        self.assertIn("max_tokens", ctx.exception.details.get("message", ""))

    def test_g3_text_only_and_no_vision_tool_gating(self):
        # Global TOOLS must never be mutated
        orig_measure_props = set(TOOLS["measure"].properties.keys())
        orig_preview_props = set(TOOLS["preview"].properties.keys())

        no_vis = toolset("analysis", vision=False)
        self.assertNotIn("observe_plot", no_vis)
        self.assertIn("measure", no_vis)
        self.assertIn("preview", no_vis)
        self.assertIn("commit_result", no_vis)
        self.assertNotIn("image", no_vis["preview"].properties)
        self.assertNotIn("image_id", no_vis["measure"].properties)
        # Global TOOLS intact
        self.assertEqual(set(TOOLS["measure"].properties.keys()), orig_measure_props)
        self.assertEqual(set(TOOLS["preview"].properties.keys()), orig_preview_props)

        # Text-only: empty toolset and clean prompt
        self.assertEqual(toolset("analysis", tool_calling=False), {})
        txt_prompt = prompts.compose("analysis", tool_calling=False, vision=False,
                                     target_binding={"sample_alias": "SECRET_SAMPLE"},
                                     project={"project_id": "secret_proj"})
        self.assertNotIn("SECRET_SAMPLE", txt_prompt)
        self.assertNotIn("secret_proj", txt_prompt)

        # Model returning unexpected tool in text-only turn must NOT execute
        caps_txt = resolve_capabilities("p", "http://localhost", "txt", {"preset": "text_only", "fields": {}})
        s_txt = Settings("", "http://localhost", "txt", capabilities=caps_txt)
        history = [
            {"role": "user", "content": "old q"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
            {"role": "assistant", "content": "old answer"},
        ]
        turn = Turn(s_txt, {}, "hello", history=history)
        self.assertTrue(all(m.get("role") != "tool" and "tool_calls" not in m for m in turn.messages))
        resp = {
            "choices": [{"finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "bad", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}}],
            }}],
            "usage": {"total_tokens": 5},
        }
        turn.request(transport=lambda s, b, t, d: resp)
        with self.assertRaises(Rejected) as ctx:
            turn.receive(resp)
        self.assertEqual(ctx.exception.code, "unexpected_tools")

    def test_g4_sse_interleaved_tools_usage_chunk_and_json_parity(self):
        settings = Settings("", "http://localhost", "m")
        sse_lines = [
            b'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"id":"c2","function":{"name":"measure","arguments":"{\\"op"}}]}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"get_workspace","arguments":"{}"}}]}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"lo","tool_calls":[{"index":1,"function":{"arguments":"eration\\":\\"stats\\"}"}}]}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}\n',
            b'data: [DONE]\n',
        ]
        conn_sse = _FakeConnection(_FakeResponse(200, sse_lines))
        with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn_sse, {})):
            out_sse = stream(settings, {"messages": []}, 10)

        caps_json = resolve_capabilities("p", "http://localhost", "m", {
            "preset": "generic", "fields": {"response_mode": "json", "stream_usage": False},
        })
        json_payload = {
            "choices": [{"finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "hello",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
                    {"id": "c2", "type": "function", "function": {"name": "measure", "arguments": '{"operation":"stats"}'}},
                ],
            }}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }
        conn_json = _FakeConnection(_FakeResponse(200, [json.dumps(json_payload).encode("utf-8")]))
        with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn_json, {})):
            out_json = stream(Settings("", "http://localhost", "m", capabilities=caps_json), {"messages": []}, 10)

        self.assertEqual(out_sse, out_json)

        # Error payload disguised as HTTP 200 JSON must fail cleanly
        conn_bad = _FakeConnection(_FakeResponse(200, [b'{"error":{"message":"bad"}}']))
        with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn_bad, {})):
            with self.assertRaises(Rejected) as ctx:
                stream(Settings("", "http://localhost", "m", capabilities=caps_json), {"messages": []}, 10)
        self.assertEqual(ctx.exception.code, "incomplete_response")

    def test_g5_image_role_tool_vs_user_ephemeral_and_single_send(self):
        png_a = b"\x89PNG-A"
        png_b = b"\x89PNG-B"
        for role_mode in ("tool", "user"):
            caps = resolve_capabilities("p", "https://gw.example.org/v1", "vl", {
                "preset": "generic", "fields": {"vision": True, "image_role": role_mode},
            })
            settings = Settings("sk-vl-12345678", "https://gw.example.org/v1", "vl", capabilities=caps)
            turn = Turn(settings, {"observe_plot": TOOLS["observe_plot"], "get_workspace": TOOLS["get_workspace"]}, "look")
            sess = _FakeImageSession({"img-a": png_a, "img-b": png_b})
            captured: List[Dict[str, Any]] = []

            def make_batch_reply():
                return {
                    "choices": [{"finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": "",
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "observe_plot", "arguments": "{}"}},
                            {"id": "c2", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
                            {"id": "c3", "type": "function", "function": {"name": "observe_plot", "arguments": "{}"}},
                        ],
                    }}],
                    "usage": {"total_tokens": 10},
                }

            r1 = turn.request(transport=lambda s, b, t, d: make_batch_reply())
            turn.receive(r1)
            turn.hold_batch()
            # Execute 2 images + 1 text tool
            turn.settle("c1", "observe_plot", {}, {"ok": True, "image_id": "img-a", "bytes": len(png_a)}, session=sess)
            turn.settle("c2", "get_workspace", {}, {"ok": True, "sources": []}, session=sess)
            turn.settle("c3", "observe_plot", {}, {"ok": True, "image_id": "img-b", "bytes": len(png_b)}, session=sess)

            def cap_transport(s, body, t, d):
                captured.append(json.loads(json.dumps(body)))
                return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "seen"}}],
                        "usage": {"total_tokens": 12}}

            r2 = turn.request(transport=cap_transport)
            self.assertEqual(turn.receive(r2), "seen")
            sent_msgs = captured[0]["messages"]
            if role_mode == "tool":
                tool_msgs = [m for m in sent_msgs if m["role"] == "tool"]
                self.assertEqual(len(tool_msgs), 3)
                self.assertIsInstance(tool_msgs[0]["content"], list)
                self.assertIsInstance(tool_msgs[1]["content"], str)
                self.assertIsInstance(tool_msgs[2]["content"], list)
                self.assertIn(base64.b64encode(png_a).decode(), json.dumps(tool_msgs[0]))
                self.assertIn(base64.b64encode(png_b).decode(), json.dumps(tool_msgs[2]))
            else:
                # All 3 tool messages stay plain text in order, followed by ONE ephemeral user multimodal message
                tool_indices = [i for i, m in enumerate(sent_msgs) if m["role"] == "tool"]
                self.assertEqual(len(tool_indices), 3)
                self.assertTrue(all(isinstance(sent_msgs[i]["content"], str) for i in tool_indices))
                ephem = sent_msgs[tool_indices[-1] + 1]
                self.assertEqual(ephem["role"], "user")
                self.assertIsInstance(ephem["content"], list)
                dumped = json.dumps(ephem, ensure_ascii=False)
                self.assertIn("c1", dumped)
                self.assertIn("img-a", dumped)
                self.assertIn("c3", dumped)
                self.assertIn("img-b", dumped)
                self.assertLess(dumped.index("img-a"), dumped.index("img-b"))
                self.assertIn(base64.b64encode(png_a).decode(), dumped)
                self.assertIn(base64.b64encode(png_b).decode(), dumped)
                # Ephemeral message MUST NOT persist in turn.messages history
                self.assertFalse(any(isinstance(m.get("content"), list) for m in turn.messages))

            # Each image sent only once
            self.assertEqual(sess.taken, ["img-a", "img-b"])
            self.assertEqual(turn._images, {})


class TaskContinuityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a, self.b = [
            Provider(i * 16, "Svc" + i, "https://a.example.org/v1", "m1", "sk-test-123456")
            for i in ("1", "2")
        ]
        providers = _FakeProviderStore([self.a, self.b], active=self.a.id)
        self.cfg = AgentConfig(settings=_DictSettings(), store=providers)
        self.cfg.reload(emit=False)
        self.store = SessionStore(Path(tmp.name))
        self.requests = []
        self.restart()

    def restart(self):
        runtime = _MiniRuntime(self.cfg, self.store)
        if hasattr(self, "ctrl"):
            self.ctrl.close()
            runtime._session = self.store.load(self.ctrl.session_id)
            self.assertIsNotNone(runtime._session)
        self.ctrl = ChatController(runtime, config=self.cfg, transport=self.respond)
        self.addCleanup(self.ctrl.close)

    def respond(self, settings, body, tools, delta):
        self.requests.append(json.dumps(body["messages"], ensure_ascii=False))
        return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"total_tokens": 10}}

    def test_restart_model_change_and_round_trip(self):
        self.ctrl.send("original-a", wait=True)
        self.assertEqual(self.store.load(self.ctrl.session_id).task["state"], "done")
        self.restart()
        self.assertFalse(self.ctrl._restorable_pending)
        self.cfg.save(Provider(self.a.id, self.a.name, self.a.endpoint, "m2", "sk-test-123456"))
        self.ctrl.send("followup-a", wait=True)
        self.assertIn("original-a", self.requests[-1])
        self.ctrl.session.project_id = "private_project"
        self.cfg.set_active(self.b.id)
        self.ctrl.send("private-b", wait=True)
        self.assertNotIn("original-a", self.requests[-1])
        self.restart()
        self.ctrl.send("second-b", wait=True)
        self.assertNotIn("original-a", self.requests[-1])
        self.assertNotIn("followup-a", self.requests[-1])
        self.assertFalse(self.ctrl.session.project_id)
        self.cfg.set_active(self.a.id)
        self.ctrl.send("继续", wait=True)
        self.assertIn("original-a", self.requests[-1])
        self.assertNotIn("private-b", self.requests[-1])
        self.assertEqual(self.ctrl.session.project_id, "private_project")
        self.assertEqual(self.ctrl.task.goal, "followup-a")

    def test_interrupted_turn_keeps_goal_and_id(self):
        self.ctrl.transport = mock.Mock(side_effect=Rejected("connect_error"))
        self.ctrl.send("核对已完成的步骤", wait=True)
        task_id = self.ctrl.task.id
        self.assertEqual(self.store.load(self.ctrl.session_id).task["state"], "paused")
        self.restart()
        self.assertTrue(self.ctrl.send("继续", wait=True)["ok"])
        self.assertEqual(self.ctrl.task.id, task_id)
        self.assertEqual(self.ctrl.task.goal, "核对已完成的步骤")
        self.assertIn(self.ctrl.task.goal, self.requests[-1])
        self.assertEqual(self.store.load(self.ctrl.session_id).task["state"], "done")

    def test_handoff_only_sends_reviewed_text(self):
        self.ctrl.transport = mock.Mock(side_effect=Rejected("connect_error"))
        self.ctrl.send("private-goal contact@example.org", wait=True)
        self.restart()
        self.cfg.set_active(self.b.id)
        review = self.ctrl.restore_continue()
        self.assertEqual(review["error_code"], "handoff_required")
        self.assertNotIn("contact@example.org", review["draft"])
        self.assertTrue(self.ctrl._restorable_pending)
        self.assertFalse(self.requests)
        self.assertTrue(self.ctrl.send_handoff("reviewed", review["recipient"], review["session_id"])["ok"])
        self.ctrl.wait_idle()
        self.assertIn("reviewed", self.requests[-1])
        self.assertNotIn("private-goal", self.requests[-1])
        self.cfg.set_active(self.a.id)
        self.ctrl.send("继续", wait=True)
        self.assertIn("private-goal", self.requests[-1])
        self.assertNotIn("reviewed", self.requests[-1])


class LifecycleBudgetAndSecurityTests(unittest.TestCase):
    """G6-G10 and R2: image auth, switching, retry counts, context/budget, token accounting & export."""

    def test_g6_image_ownership_and_no_retry_on_image_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _DictSettings()
            store = _FakeProviderStore([Provider("1" * 16, "DS", "https://api.deepseek.com", "deepseek-flash", "sk-12345678")], active="1" * 16)
            cfg = AgentConfig(settings=settings, store=store)
            cfg.reload(emit=False)
            rt = _MiniRuntime(cfg, SessionStore(Path(tmp)))
            # Put an image owned by another session
            rt._images["img-other"] = b"secret-other"
            rt._plot_refs["img-other"] = {"image_id": "img-other", "caller_id": "agent", "session_id": "other-session"}
            # Put an image with missing metadata
            rt._images["img-orphan"] = b"orphan-data"
            self.assertIsNone(rt.take_image("img-other", caller_id="agent", session_id="s1"))
            self.assertIn("img-other", rt._images)  # Not consumed!
            self.assertIsNone(rt.take_image("img-orphan", caller_id="agent", session_id="s1"))
            self.assertIn("img-orphan", rt._images)

            # Image request encountering 429 must send only once (zero retry)
            ds_settings = cfg.settings()
            turn = Turn(ds_settings, {"observe_plot": TOOLS["observe_plot"]}, "look")
            sess = _FakeImageSession({"img-1": b"\x89PNG-1"})
            turn._commit("c1", "observe_plot", {}, {"ok": True, "image_id": "img-1"}, sess)
            attempts = [0]

            def fail_429(s, b, t, d):
                attempts[0] += 1
                raise Rejected("HTTP 429", status=429, stage="response")

            with self.assertRaises(Rejected):
                turn.request(transport=fail_429)
            self.assertEqual(attempts[0], 1)

    def test_g7_switching_cancels_old_and_isolates_unrelated_and_recipients(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Provider("1" * 16, "SvcA", "https://a.example.org/v1", "m1", "sk-aaaa-123456")
            p2 = Provider("2" * 16, "SvcB", "https://a.example.org/v1", "m1", "sk-bbbb-123456")
            store = _FakeProviderStore([p1, p2], active=p1.id)
            cfg = AgentConfig(settings=_DictSettings(), store=store)
            cfg.reload(emit=False)
            rt = _MiniRuntime(cfg, SessionStore(Path(tmp)))
            ctrl = ChatController(rt, config=cfg, transport=lambda s, b, t, d: {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"total_tokens": 10},
            })
            self.addCleanup(ctrl.close)

            # Send Turn 1 on SvcA
            res = ctrl.send("secret-turn-1", wait=True)
            self.assertTrue(res["ok"])
            self.assertTrue(ctrl.session.recipient_key)

            # Editing unrelated SvcB does NOT change SvcA's identity
            before_id = ctrl._active_config_identity()
            cfg.save(Provider(p2.id, "SvcB-renamed", p2.endpoint, p2.model, "sk-bbbb-999999"))
            self.assertEqual(ctrl._active_config_identity(), before_id)

            # Switching active provider to SvcB (even SAME URL & SAME model name!) isolates history!
            captured_msgs: List[Any] = []
            ctrl.transport = lambda s, b, t, d: (
                captured_msgs.append(b["messages"]) or {
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "new-svc"}}],
                    "usage": {"total_tokens": 5},
                }
            )
            cfg.set_active(p2.id)
            res2 = ctrl.send("fresh-question", wait=True)
            self.assertTrue(res2["ok"])
            self.assertNotIn("secret-turn-1", json.dumps(captured_msgs[0], ensure_ascii=False))
            self.assertTrue(any(e.get("code") == "recipient_switched" for e in ctrl.session.entries))

    def test_g8_max_retries_0_1_2_and_read_timeout_no_retry(self):
        for max_retries in (0, 1, 2):
            caps = resolve_capabilities("p", "http://localhost", "m", {
                "preset": "generic", "fields": {"max_retries": max_retries},
            })
            settings = Settings("", "http://localhost", "m", capabilities=caps)
            turn = Turn(settings, {}, "hi", sleep_wait=lambda w, t: False, rand=lambda: 0.0)
            calls = [0]

            def always_503(s, b, t, d):
                calls[0] += 1
                raise Rejected("HTTP 503", status=503, stage="response")

            with self.assertRaises(Rejected):
                turn.request(transport=always_503)
            self.assertEqual(calls[0], 1 + max_retries)

        # Read timeout & TLS error must send only once even with max_retries=2
        s2 = Settings("", "http://localhost", "m")
        for exc in (socket.timeout("read timed out"), ssl.SSLError("bad cert")):
            conn = _FakeConnection(connect_error=(exc if isinstance(exc, ssl.SSLError) else None),
                                   read_error=(exc if not isinstance(exc, ssl.SSLError) else None))
            calls = [0]

            def wrap_stream(s, b, t, d):
                calls[0] += 1
                with mock.patch("bandscope.builtin.agent.deepseek._connect", return_value=(conn, {})):
                    return stream(s, b, t, d)

            turn = Turn(s2, {}, "hi", sleep_wait=lambda w, t: False, rand=lambda: 0.0)
            with self.assertRaises(Rejected):
                turn.request(transport=wrap_stream)
            self.assertEqual(calls[0], 1)

    def test_g9_budget_boundary_256_vs_255_and_context_cap(self):
        caps = resolve_capabilities("p", "http://localhost", "m", {
            "preset": "generic", "fields": {"context_window": 8000, "max_output_tokens": 1024},
        })
        settings = Settings("", "http://localhost", "m", capabilities=caps)
        turn = Turn(settings, {}, "hi", context=1_000_000, budget=1000)
        self.assertEqual(turn.window, 8000)
        inp = turn._size()
        # Exactly 256 remaining -> allowed
        turn.tokens = 1000 - inp - 256
        self.assertEqual(turn._output_room(), 256)
        # 255 remaining -> rejected with budget_exceeded
        turn.tokens = 1000 - inp - 255
        with self.assertRaises(Rejected) as ctx:
            turn._output_room()
        self.assertEqual(ctx.exception.code, "budget_exceeded")

    def test_g10_single_settlement_100_130_150_and_unknown_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp)
            p1 = Provider("1" * 16, "Local", "http://localhost", "m1", "")
            cfg = AgentConfig(settings=_DictSettings(), store=_FakeProviderStore([p1], active=p1.id))
            cfg.reload(emit=False)
            ss = SessionStore(store_dir)
            rt = _MiniRuntime(cfg, ss)
            rt._session.tokens = 100
            step = [0]

            def two_step_transport(s, b, t, d):
                step[0] += 1
                if step[0] == 1:
                    return {
                        "choices": [{"finish_reason": "tool_calls", "message": {
                            "role": "assistant", "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
                                {"id": "c2", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}},
                            ],
                        }}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                    }
                return {
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }

            ctrl = ChatController(rt, config=cfg, transport=two_step_transport)
            self.addCleanup(ctrl.close)
            ctrl.send("run", wait=True)
            self.assertEqual(ctrl.session.tokens, 150)
            reopened = ss.load(ctrl.session.id)
            self.assertEqual(reopened.tokens, 150)
            self.assertEqual(reopened.turns[-1]["usage_source"], "reported")

            # Check mid-turn snapshot logic directly: 100 + 30 = 130
            turn = Turn(cfg.settings(), {"get_workspace": TOOLS["get_workspace"]}, "mid")
            resp1 = turn.request(transport=lambda s, b, t, d: {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "mid"}}],
                "usage": {"total_tokens": 30},
            })
            turn.receive(resp1)
            self.assertEqual(100 + turn.tokens, 130)

            # Usage extraction: missing usage on failed request -> unknown (not reported 0)
            self.assertEqual(extract_usage({}), (0, 0, 0, "unknown"))
            # Missing usage with sent/reply -> estimated
            _p, _c, total, src = extract_usage({}, sent_messages=[{"role": "user", "content": "abcd" * 5}])
            self.assertEqual(src, "estimated")
            self.assertGreater(total, 0)

    def test_r2_export_redacts_secrets_urls_images_and_reasoning(self):
        session = Session(title="export-check")
        session.messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "done", "reasoning_content": "PRIVATE_REASONING_TOKEN"},
        ]
        session.turns = [{
            "index": 0, "started": 1.0, "ended": 2.0, "model": "gpt-x",
            "endpoint_host": "gw.example.org", "effort": "high",
            "response_mode": "json", "usage_source": "estimated",
            "capabilities": {"preset": "openai", "tool_calling": True, "vision": True, "image_role": "user",
                             "reasoning_format": "effort", "output_field": "max_completion_tokens",
                             "stream_usage": False, "tested_status": "untested"},
            "requests": [{"started": 1.0, "ended": 2.0, "total_tokens": 42,
                          "usage_source": "estimated", "response_mode": "json",
                          "attempt_count": 2, "last_retry_reason": "http_429", "retry_wait_ms": 600}],
        }]
        bundle = agent_export.build(session, secrets=("sk-SUPERSECRETKEY12345",))
        session_json = bundle.text("session.json")
        session_md = bundle.text("session.md")
        self.assertNotIn("PRIVATE_REASONING_TOKEN", session_json)
        self.assertNotIn("sk-SUPERSECRETKEY12345", session_json)
        self.assertIn("json", session_md)
        self.assertIn("估算", session_md)
        self.assertIn("http_429", session_md)


if __name__ == "__main__":
    unittest.main()
