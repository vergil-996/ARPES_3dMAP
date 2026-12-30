"""Responses and Messages adapters for the Agent's internal Chat turn format.

No network calls here. The transport owns authentication, cancellation and
retry decisions. All tool calls still pass through Turn.receive and admission.
"""
from __future__ import annotations

import json

from .jobs import cancel_requested
from .recovery import _object, _reject_constant
from .tools import Rejected


def _content(content, anthropic):
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if part["type"] == "text":
            parts.append({"type": "text" if anthropic else "input_text", "text": part["text"]})
            continue
        url = part["image_url"]["url"]
        prefix = "data:image/png;base64,"
        if not url.startswith(prefix):
            raise Rejected("image_declined")
        if anthropic:
            parts.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": url[len(prefix):],
            }})
        else:
            parts.append({"type": "input_image", "image_url": url})
    return parts


def _messages_input(messages):
    result = []
    outstanding = set()
    receipts = None
    for msg in messages:
        role = msg["role"]
        content = _content(msg.get("content") or "", True)
        if outstanding and role != "tool":
            raise Rejected("unpaired_calls")
        if role == "tool":
            # A whole parallel tool batch belongs in the next single user turn.
            call_id = msg.get("tool_call_id")
            if call_id not in outstanding:
                raise Rejected("unpaired_calls")
            outstanding.remove(call_id)
            if receipts is None:
                receipts = []
                result.append({"role": "user", "content": receipts})
            receipts.append({"type": "tool_result", "tool_use_id": call_id, "content": content})
        elif role == "assistant":
            receipts = None
            blocks = list(msg.get("_wire_reasoning", ()))
            if content:
                blocks.append({"type": "text", "text": content})
            for call in msg.get("tool_calls", ()):
                outstanding.add(call["id"])
                fn = call["function"]
                blocks.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                               "input": json.loads(fn["arguments"])})
            if blocks:
                result.append({"role": role, "content": blocks})
        elif content:
            if receipts is not None and isinstance(content, list):
                # One-shot user-role observations follow every tool result.
                receipts.extend(content)
            else:
                result.append({"role": role, "content": content})
            receipts = None
    if outstanding:
        raise Rejected("unpaired_calls")
    return result


def _responses_input(messages):
    result = []
    for msg in messages:
        content = _content(msg.get("content") or "", False)
        if msg["role"] == "tool":
            result.append({"type": "function_call_output", "call_id": msg["tool_call_id"], "output": content})
            continue
        result.extend(msg.get("_wire_reasoning", ()))
        if content:
            result.append({"role": msg["role"], "content": content})
        for call in msg.get("tool_calls", ()):
            fn = call["function"]
            result.append({"type": "function_call", "call_id": call["id"], "name": fn["name"],
                           "arguments": fn["arguments"]})
    return result


def native_body(api, payload):
    """Translate only supported fields, after the common capability checks."""
    anthropic = api == "anthropic-messages"
    body = {"model": payload["model"], "stream": payload["stream"]}
    system = []
    messages = []
    for msg in payload["messages"]:
        if msg["role"] == "system":
            system.append(msg["content"])
        else:
            messages.append(msg)
    if system:
        body["system" if anthropic else "instructions"] = "\n".join(system)
    limit = payload.get("max_tokens", payload.get("max_completion_tokens"))
    if limit is not None:
        body["max_tokens" if anthropic else "max_output_tokens"] = limit
    tools = [tool["function"] for tool in payload.get("tools", ())]
    effort = payload.get("reasoning_effort")
    disabled = effort == "none" or payload.get("thinking", {}).get("type") == "disabled"
    if anthropic:
        body["messages"] = _messages_input(messages)
        if tools:
            body["tools"] = [{"name": fn["name"], "description": fn.get("description", ""),
                              "input_schema": fn["parameters"]} for fn in tools]
        if disabled:
            body["thinking"] = {"type": "disabled"}
        elif effort:
            body["output_config"] = {"effort": effort}
    else:
        body["store"] = False
        body["input"] = _responses_input(messages)
        if tools:
            # BandScope schemas have optional fields. Use local tool admission
            # instead of asking Responses to make every property required.
            body["tools"] = [{"type": "function", **fn, "strict": False} for fn in tools]
        if disabled or effort:
            body["reasoning"] = {"effort": "none" if disabled else effort}
    return body


def _invalid(reason="invalid_native_response"):
    return Rejected("incomplete_response", reason=reason, stage="stream")


def _decode(raw):
    # Check duplicate fields before serializing Messages tool input to a string.
    data = json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
    if not isinstance(data, dict) or data.get("error") or data.get("type") == "error":
        raise _invalid()
    return data


def _usage(source, anthropic):
    result = {}
    for field, target in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
                          ("total_tokens", "total_tokens")):
        value = source.get(field)
        if type(value) is int and value >= 0:
            result[target] = value
    if anthropic and "prompt_tokens" in result:
        for field in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            count = source.get(field)
            if type(count) is int and count > 0:
                result["prompt_tokens"] += count
    return result


def _finish(data, anthropic):
    if anthropic:
        if data.get("role", "assistant") != "assistant":
            raise _invalid()
        finish = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls",
                  "max_tokens": "length", "refusal": "content_filter"}.get(data.get("stop_reason"))
    else:
        status = data.get("status")
        finish = "stop" if status == "completed" else None
        if status == "incomplete":
            reason = (data.get("incomplete_details") or {}).get("reason")
            finish = {"max_output_tokens": "length", "content_filter": "content_filter"}.get(reason)
    if not finish:
        raise _invalid("invalid_finish_reason")
    return finish


def _call(item, anthropic):
    if anthropic:
        if not isinstance(item["input"], dict):
            raise _invalid("invalid_tool_calls")
        arguments = json.dumps(item["input"], ensure_ascii=False, allow_nan=False)
        call_id = item["id"]
    else:
        if item.get("status", "completed") != "completed":
            raise _invalid("invalid_tool_calls")
        arguments = item["arguments"]
        call_id = item["call_id"]
    name = item["name"]
    if not all(isinstance(value, str) and value for value in (name, arguments, call_id)):
        raise _invalid("invalid_tool_calls")
    return {"type": "function", "id": call_id, "function": {"name": name, "arguments": arguments}}


def _reply(data, anthropic):
    if data.get("error"):
        raise _invalid()
    finish = _finish(data, anthropic)
    blocks = data["content" if anthropic else "output"]
    if not isinstance(blocks, list):
        raise _invalid()
    texts, summaries, replay, calls = [], [], [], []
    for item in blocks:
        kind = item["type"]
        if kind == ("tool_use" if anthropic else "function_call"):
            # Never dispatch part of a native tool batch on truncation.
            if finish in ("length", "content_filter"):
                continue
            if anthropic and finish != "tool_calls":
                raise _invalid("unexpected_tool_calls")
            calls.append(_call(item, anthropic))
        elif anthropic and kind == "text":
            texts.append(item["text"])
        elif anthropic and kind in ("thinking", "redacted_thinking"):
            if kind == "thinking":
                summaries.append(item.get("thinking", ""))
            replay.append({k: item[k] for k in ("type", "thinking", "signature", "data") if k in item})
        elif not anthropic and kind == "message":
            if item.get("role", "assistant") != "assistant":
                raise _invalid()
            for part in item["content"]:
                if part["type"] == "output_text":
                    texts.append(part["text"])
                elif part["type"] == "refusal":
                    finish = "content_filter"
        elif not anthropic and kind == "reasoning":
            summary = [part["text"] for part in item.get("summary", ()) if part["type"] == "summary_text"]
            summaries.extend(summary)
            if item.get("encrypted_content"):
                replay.append({"type": "reasoning", "encrypted_content": item["encrypted_content"],
                               "summary": [{"type": "summary_text", "text": s} for s in summary]})
    message = {"role": "assistant", "content": "".join(texts)}
    if finish == "tool_calls" and not calls:
        raise _invalid("missing_tool_calls")
    if calls and finish != "content_filter":
        message["tool_calls"] = calls
        finish = "tool_calls"
        if replay:
            message["_wire_reasoning"] = replay
    if summaries:
        message["reasoning_content"] = "".join(summaries)
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": _usage(data.get("usage") or {}, anthropic)}


def native_json(api, raw):
    try:
        return _reply(_decode(raw), api == "anthropic-messages")
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
        raise _invalid() from exc


def _responses_stream(events, emit):
    # The terminal event includes the canonical output, including complete
    # function arguments. Deltas alone must never cause a dispatch.
    for event in events:
        kind = event["type"]
        if kind in ("response.output_text.delta", "response.reasoning_summary_text.delta"):
            emit("content" if kind == "response.output_text.delta" else "reasoning_content", event["delta"])
        elif kind in ("response.completed", "response.incomplete"):
            response = event["response"]
            if kind != "response." + response["status"]:
                raise _invalid()
            return _reply(response, False)
        elif kind == "response.failed":
            raise _invalid("stream_failed")
    raise _invalid("stream_eof_without_done")


def _messages_stream(events, emit):
    message = None
    block = None
    pending_inputs = []
    for event in events:
        kind = event["type"]
        if kind == "ping":
            continue
        if kind == "message_start":
            if message is not None:
                raise _invalid()
            message = event["message"]
            if message.get("content") or message.get("stop_reason"):
                raise _invalid()
            message["content"] = []
            continue
        if message is None:
            raise _invalid()
        if kind.startswith("content_block_"):
            index = event["index"]
            if type(index) is not int or index != len(message["content"]) or message.get("stop_reason"):
                raise _invalid()
        if kind == "content_block_start":
            if block is not None:
                raise _invalid()
            block = event["content_block"]
            args, texts, signatures = [], [], []
        elif kind == "content_block_delta":
            delta = event["delta"]
            field = delta["type"]
            if block is None:
                raise _invalid()
            if field == "input_json_delta" and block["type"] == "tool_use":
                args.append(delta["partial_json"])
            elif field == "text_delta" and block["type"] == "text":
                texts.append(delta["text"])
                emit("content", delta["text"])
            elif field == "thinking_delta" and block["type"] == "thinking":
                texts.append(delta["thinking"])
                emit("reasoning_content", delta["thinking"])
            elif field == "signature_delta" and block["type"] == "thinking":
                signatures.append(delta["signature"])
            elif field != "citations_delta":
                raise _invalid()
        elif kind == "content_block_stop":
            if block is None:
                raise _invalid()
            if texts:
                key = "thinking" if block["type"] == "thinking" else "text"
                block[key] = block.get(key, "") + "".join(texts)
            if signatures:
                block["signature"] = block.get("signature", "") + "".join(signatures)
            if args:
                # Delay parsing until the stop reason is known. The last
                # tool block may be partial when max_tokens is exhausted.
                if block.get("input"):
                    raise _invalid("ambiguous_tool_input")
                pending_inputs.append((block, "".join(args)))
            message["content"].append(block)
            block = None
        elif kind == "message_delta":
            if message.get("stop_reason"):
                raise _invalid()
            message["stop_reason"] = event["delta"]["stop_reason"]
            message.setdefault("usage", {}).update(event.get("usage") or {})
        elif kind == "message_stop":
            if block is not None and message.get("stop_reason") != "max_tokens":
                raise _invalid("unfinished_content_block")
            if message.get("stop_reason") == "tool_use":
                for item, raw in pending_inputs:
                    item["input"] = json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
            return _reply(message, True)
    raise _invalid("stream_eof_without_done")


def native_stream(api, response, emit, cancel_token, limit):
    def events():
        total = 0
        for line in response:
            if cancel_requested(cancel_token):
                raise Rejected("cancelled", stage="stream")
            total += len(line)
            if total > limit:
                raise _invalid("response_too_large")
            if line.startswith(b"data:"):
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    break
                if raw:
                    yield _decode(raw)

    reader = _messages_stream if api == "anthropic-messages" else _responses_stream
    return reader(events(), emit)
