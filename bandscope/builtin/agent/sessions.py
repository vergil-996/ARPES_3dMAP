"""Conversation sessions on disk: model history, transcript entries and usage.

A session keeps the replayable ``messages``, the visible ``entries`` (user, reply,
reasoning, tool call, notice, approval) that context compaction never trims, one
``turns`` observation per finished turn and the system prompts those turns used.
Files are plain JSON under the user profile.
"""
from __future__ import annotations

import errno
import json
import math
import os
import re
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .tools import LIBRARY_TOOLS, TOOLS, Rejected
from bandscope.app_metadata import APP_NAME
from bandscope.contracts.plugin import PLUGIN_ID_PATTERN

VERSION = 1
_ID = re.compile(r"[0-9a-f]{32}")
_KINDS = ("user", "assistant", "reasoning", "tool", "notice", "approval",
          "question", "plan", "goal", "plugin", "skill", "choice", "permission")
_CARD_KINDS = ("question", "plan", "goal", "plugin", "skill", "choice", "permission")
_MAX_FILE = 16 * 1024 * 1024
_MAX_TEXT = 2 * 1024 * 1024
_MAX_RESULT = 400 * 1024
#: Distinct system prompts one session keeps, and the size of each.
MAX_PROMPTS = 8
MAX_PROMPT_TEXT = 16 * 1024
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")
_MAX_LIST = 1000
PROJECT_TOOLS = frozenset({
    "write_project_file", "edit_project_file", "delete_project_file",
    "test_project", "test_plugin_interaction",
    "load_project", "reload_project", "rollback_project",
})


def _valid_project_id(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if PLUGIN_ID_PATTERN.fullmatch(text) else ""


def infer_session_project_id(session) -> str:
    """Resolve a session's plugin project from explicit binding, plugin cards, or tool history."""
    bound = _valid_project_id(getattr(session, "project_id", ""))
    if bound:
        return bound
    for entry in reversed(getattr(session, "entries", None) or ()):
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == "plugin":
            found = _valid_project_id(entry.get("project_id"))
            if found:
                return found
            continue
        if kind != "tool" or str(entry.get("name") or "") not in PROJECT_TOOLS:
            continue
        result = entry.get("result")
        if isinstance(result, dict) and result.get("ok") is False:
            continue
        for source in (entry.get("args"), result):
            if isinstance(source, dict):
                found = _valid_project_id(source.get("project_id"))
                if found:
                    return found
    return ""


class SessionTooLargeError(OSError):
    """Even without provider caches this session cannot be reloaded."""


def describe_save_failure(exc: Exception) -> str:
    """Path-free diagnosis for both the local UI and tool receipts."""
    code = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if isinstance(exc, SessionTooLargeError):
        return "会话超过保存上限，请导出会话后新建对话"
    if winerror in (32, 33) or code == errno.EBUSY:
        return "会话文件正被占用，请解除占用后重试"
    if code in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)) or winerror in (39, 112):
        return "会话目录所在磁盘空间或配额不足，请释放空间后重试"
    if isinstance(exc, (FileExistsError, IsADirectoryError, NotADirectoryError)):
        return "会话文件或目录与已有路径冲突，请检查数据目录"
    if isinstance(exc, PermissionError) or code in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "系统拒绝写入会话文件，请检查目录是否可写或文件是否被占用"
    if isinstance(exc, (TypeError, ValueError, RecursionError, OverflowError)):
        return "无法将会话内容转换为可保存的格式，请导出会话后反馈"
    return "会话保存失败，请重试或导出会话后反馈"


def default_root() -> Path:
    """Where sessions live for the current user."""
    override = os.environ.get("BANDSCOPE_AGENT_HOME", "").strip()
    if override:
        return Path(override).expanduser() / "sessions"
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "agent" / "sessions"


def auto_title(text):
    """First line of the first question, short enough for the session list."""
    line = " ".join(text.split())[:24]
    return line + ("…" if len(" ".join(text.split())) > 24 else "") or "新对话"


def clean_message(message):
    """A replayable copy of one model message, or None when it is not usable."""
    if not isinstance(message, dict):
        return None
    role = message.get("role")
    content = message.get("content")
    if content is None:
        content = ""
    if role in ("user", "assistant") and isinstance(content, str) and len(content) <= _MAX_TEXT:
        clean = {"role": role, "content": content}
        calls = message.get("tool_calls")
        if role == "assistant" and isinstance(calls, list) and calls:
            clean["tool_calls"] = [_call(call) for call in calls]
            if any(call is None for call in clean["tool_calls"]):
                return None
        return clean
    if (role == "tool" and isinstance(content, str) and len(content) <= _MAX_TEXT
            and isinstance(message.get("tool_call_id"), str) and message["tool_call_id"]):
        return {"role": "tool", "tool_call_id": message["tool_call_id"], "content": content}
    return None


def _call(call):
    function = call.get("function") if isinstance(call, dict) else None
    if (not isinstance(call, dict) or not isinstance(call.get("id"), str) or not call["id"]
            or not isinstance(function, dict) or not isinstance(function.get("name"), str)
            or not function["name"] or not isinstance(function.get("arguments"), str)):
        return None
    return {"id": call["id"], "type": "function",
            "function": {"name": function["name"], "arguments": function["arguments"]}}


INTERNAL_CHECK_TOOL = "check_requirements"
INTERNAL_NON_REPLAYABLE_TOOLS = frozenset({INTERNAL_CHECK_TOOL})


def _non_replayable(name):
    """Interaction, internal-check, and retired tools stay visible as history but are never replayed."""
    if name in LIBRARY_TOOLS or name in INTERNAL_NON_REPLAYABLE_TOOLS:
        return True
    spec = TOOLS.get(name)
    return bool(spec is not None and spec.interaction)


def replayable(messages):
    """Longest prefix that a service accepts again: every tool call keeps its results."""
    out, index = [], 0
    while index < len(messages):
        message = messages[index]
        calls = message.get("tool_calls") if message["role"] == "assistant" else None
        if calls:
            ids = [call["id"] for call in calls]
            results = messages[index + 1:index + 1 + len(ids)]
            if len(set(ids)) != len(ids):
                break
            paired = 0
            for result, call_id in zip(results, ids):
                if result["role"] != "tool" or result["tool_call_id"] != call_id:
                    break
                paired += 1
            safe, safe_results = [], []
            for call, result in zip(calls[:paired], results):
                if _non_replayable(call["function"]["name"]):
                    continue
                try:
                    body = json.loads(result["content"])
                except (ValueError, RecursionError):
                    body = None
                if isinstance(body, dict) and body.get("ok") is False:
                    call = dict(call, function=dict(call["function"], arguments="{}"))
                safe.append(call)
                safe_results.append(result)
            if safe:
                out.append(dict(message, tool_calls=safe))
                out.extend(safe_results)
            if paired != len(ids):
                break
            index += 1 + len(ids)
            continue
        if message["role"] == "tool" or (message["role"] == "assistant" and not message["content"].strip()):
            break
        out.append(message)
        index += 1
    return out


def clean_history(messages):
    """Drop provider-only fields and anything that cannot be replayed."""
    cleaned = [clean_message(message) for message in messages]
    return replayable([message for message in cleaned if message is not None])


def _plain(value):
    """JSON fallback for numpy scalars and arrays."""
    if hasattr(value, "item") and getattr(value, "shape", None) == ():
        return value.item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _finite(value):
    """Replace non-finite floats, which no strict JSON file may hold."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


def _jsonable(value):
    """Plain JSON value: numpy becomes Python types, non-finite floats become null."""
    return _finite(json.loads(json.dumps(value, default=_plain, allow_nan=True)))


def jsonable(value):
    """Plain JSON value for anything a session may hold, safe to redact and to dump."""
    return _jsonable(value)


def _add(clean, key, value):
    """Keep an optional field only when it is present and well formed."""
    if value is not None:
        clean[key] = value


def _stamp(value):
    """A finite number, or None when the field is absent or unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _seconds(value):
    """A positive duration in seconds, rounded to milliseconds, or None."""
    seconds = _stamp(value)
    return round(seconds, 3) if seconds is not None and seconds > 0 else None


def _index(value):
    """A non-negative whole number, or None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _short(value, limit):
    """A non-empty string within the limit, or None."""
    return value if isinstance(value, str) and 0 < len(value) <= limit else None


def tool_entry(name, args, result, summary="", origin="agent", time=0.0, *,
               call_id="", duration=0.0, turn=None, client=""):
    """Transcript entry for one tool call; oversized results keep only their size.

    The keyword-only fields are optional observations: call_id pairs the call with
    the model's request, duration is the wall time of the call, turn is the index
    of the turn it belongs to and client names an external MCP caller.
    """
    safe = _jsonable(result)
    size = len(json.dumps(safe, ensure_ascii=False).encode())
    if size > _MAX_RESULT:
        safe = {"truncated": True, "bytes": size}
    origin = origin if origin in ("agent", "mcp") else "agent"
    entry = {"kind": "tool", "name": name, "args": _jsonable(args) if result.get("ok", True) else {}, "result": safe,
             "summary": summary, "origin": origin, "time": time}
    _add(entry, "call_id", _short(call_id, 200))
    _add(entry, "duration", _seconds(duration))
    _add(entry, "turn", _index(turn))
    if origin == "mcp":
        _add(entry, "client", _short(client, 80))
    return entry


def _card_entry(entry, kind):
    """A structured transcript entry for plan, goal, question, plugin, Skill or choice records."""
    try:
        clean = json.loads(json.dumps(entry, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(clean, dict):
        return None
    clean["kind"] = kind
    size = len(json.dumps(clean, ensure_ascii=False).encode())
    if size > _MAX_RESULT:
        return {"kind": kind, "truncated": True, "bytes": size}
    clean.pop("time", None)
    _add(clean, "time", _stamp(entry.get("time")))
    clean.pop("turn", None)
    _add(clean, "turn", _index(entry.get("turn")))
    return clean


def _entry(entry):
    if not isinstance(entry, dict) or entry.get("kind") not in _KINDS:
        return None
    kind = entry["kind"]
    if kind in ("user", "assistant", "reasoning", "notice"):
        text = entry.get("text")
        if not isinstance(text, str) or len(text) > _MAX_TEXT:
            return None
        clean = {"kind": kind, "text": text}
        if kind == "notice":
            _add(clean, "code", _short(entry.get("code"), 64))
            _add(clean, "detail", _short(entry.get("detail"), 2000))
            _add(clean, "result_page_id", _short(entry.get("result_page_id"), 128))
            _add(clean, "result_title", _short(entry.get("result_title"), 300))
        if kind == "user":
            _add(clean, "recipient_key", _short(entry.get("recipient_key"), 64))
            # Keep the fields the controller uses to identify a user message and
            # its task context so reloading a session never creates a second copy.
            _add(clean, "id", _short(entry.get("id"), 200))
            builtin = entry.get("builtin")
            if builtin in ("plan", "goal"):
                clean["builtin"] = builtin
            skills = entry.get("skills")
            if isinstance(skills, list):
                names = [item for item in skills[:32]
                         if isinstance(item, str) and 0 < len(item) <= 80]
                if names:
                    clean["skills"] = names
        _add(clean, "time", _stamp(entry.get("time")))
        _add(clean, "turn", _index(entry.get("turn")))
        return clean
    if kind in _CARD_KINDS:
        return _card_entry(entry, kind)
    if not isinstance(entry.get("name"), str) or not entry["name"]:
        return None
    try:
        args = json.loads(json.dumps(entry.get("args", {}), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if kind == "approval":
        if not isinstance(entry.get("approved"), bool):
            return None
        clean = {"kind": kind, "name": entry["name"], "args": args, "approved": entry["approved"]}
        _add(clean, "actor", entry.get("actor") if entry.get("actor") in ("agent", "mcp") else None)
        _add(clean, "recipient", _short(entry.get("recipient"), 120))
        _add(clean, "time", _stamp(entry.get("time")))
        _add(clean, "turn", _index(entry.get("turn")))
        return clean
    try:
        result = json.loads(json.dumps(entry.get("result", {}), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if len(json.dumps(result, ensure_ascii=False).encode()) > _MAX_RESULT:
        result = {"truncated": True, "bytes": len(json.dumps(result, ensure_ascii=False).encode())}
    if isinstance(result, dict) and result.get("ok") is False:
        args = {}
    stamp = entry.get("time")
    origin = entry.get("origin") if entry.get("origin") in ("agent", "mcp") else "agent"
    clean = {"kind": "tool", "name": entry["name"], "args": args, "result": result,
             "summary": entry.get("summary") if isinstance(entry.get("summary"), str) else "",
             "origin": origin, "time": stamp if isinstance(stamp, (int, float)) else 0.0}
    _add(clean, "recipient_key", _short(entry.get("recipient_key"), 64))
    _add(clean, "task_id", _short(entry.get("task_id"), 128))
    _add(clean, "call_id", _short(entry.get("call_id"), 200))
    _add(clean, "duration", _seconds(entry.get("duration")))
    if origin == "mcp":
        _add(clean, "client", _short(entry.get("client"), 80))
    _add(clean, "turn", _index(entry.get("turn")))
    return clean


def _count(value):
    return _index(value) is not None


def _within(limit):
    return lambda value: isinstance(value, str) and len(value) <= limit


def _is_finite(value):
    return _stamp(value) is not None


_REQUEST_FIELDS = {"started": _is_finite, "ended": _is_finite, "prompt_tokens": _count,
                   "completion_tokens": _count, "total_tokens": _count, "tool_calls": _count,
                   "images": _count, "finish_reason": _within(32), "error": _within(64),
                   "attempt_count": _count, "retry_wait_ms": _count,
                   "last_retry_reason": _within(64), "http_status": _count,
                   "usage_source": _within(16), "response_mode": _within(16)}
_COMPACTION_FIELDS = {"time": _is_finite, "replaced": _count, "summarized": lambda v: isinstance(v, bool),
                      "summary_tokens": _count, "usage_source": _within(16)}
_CAP_BOOL_KEYS = ("tool_calling", "vision", "stream_usage")
_CAP_STR_KEYS = ("preset", "preset_source", "image_role", "reasoning_format", "output_field", "tested_status")
_CAP_OPT_INT_KEYS = ("context_window", "max_output_tokens")


def _capabilities_summary(value):
    if not isinstance(value, dict):
        return None
    clean = {}
    for key in _CAP_BOOL_KEYS:
        if key in value and isinstance(value[key], bool):
            clean[key] = value[key]
    for key in _CAP_STR_KEYS:
        if key in value and _within(32)(value[key]):
            clean[key] = value[key]
    for key in _CAP_OPT_INT_KEYS:
        if key in value and (value[key] is None or _count(value[key])):
            clean[key] = value[key]
    if "max_retries" in value and _count(value["max_retries"]) and value["max_retries"] <= 2:
        clean["max_retries"] = value["max_retries"]
    for key in ("effort_levels", "overridden_fields"):
        items = value.get(key)
        if isinstance(items, list) and all(_within(32)(item) for item in items[:32]):
            clean[key] = items[:32]
    return clean or None


_TURN_FIELDS = {
    "index": _count, "started": _is_finite, "ended": _is_finite, "actor": _within(16),
    "endpoint_host": _within(120), "model": _within(120), "effort": _within(16),
    "effective_effort": _within(16), "response_mode": _within(16), "usage_source": _within(16),
    "recipient_key": _within(64),
    "prompt_fingerprint": _within(64), "tool_fingerprint": _within(64),
    "context_window": _count, "steps_limit": _count, "budget": lambda v: v is None or _count(v),
    "chat_only": lambda v: isinstance(v, bool), "grant_mode": _within(16), "source_count": _count,
    "tool_calls": _count, "tool_failures": _count, "images_approved": _count,
    "stop_code": _within(64), "recovery_rounds": _count, "tokens": _count, "context_tokens": _count,
}


def _records(value, fields):
    """A bounded list of small records that keep only their known, well-formed fields."""
    if not isinstance(value, list):
        return None
    clean = []
    for item in value[:_MAX_LIST]:
        if isinstance(item, dict):
            clean.append({key: item[key] for key, rule in fields.items() if key in item and rule(item[key])})
    return clean


def _turn(value):
    """One turn record: unknown keys and ill-formed fields are dropped, the rest is kept."""
    if not isinstance(value, dict):
        return None
    try:
        value = json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    clean = {}
    for key, item in value.items():
        if key in ("requests", "compactions"):
            records = _records(item, _REQUEST_FIELDS if key == "requests" else _COMPACTION_FIELDS)
            if records is not None:
                clean[key] = records
        elif key == "tools":
            if isinstance(item, list) and all(_within(64)(name) for name in item[:64]):
                clean[key] = item[:64]
        elif key == "capabilities":
            caps = _capabilities_summary(item)
            if caps is not None:
                clean[key] = caps
        elif key in _TURN_FIELDS and _TURN_FIELDS[key](item):
            clean[key] = item
    return clean or None


def _prompts(value):
    """The few system prompts a session keeps, by fingerprint; anything else is dropped."""
    if not isinstance(value, dict):
        return {}
    clean = {}
    for key, text in value.items():
        if len(clean) >= MAX_PROMPTS:
            break
        if _FINGERPRINT.fullmatch(key) and isinstance(text, str) and len(text) <= MAX_PROMPT_TEXT:
            clean[key] = text
    return clean


def _target(value):
    """A pinned processing target record, or None when absent or ill-formed."""
    if not isinstance(value, dict):
        return None
    # The empty string explicitly pins a source-less result. A missing key is invalid.
    source_id = "" if value.get("source_id") == "" else _short(value.get("source_id"), 128)
    page_id = _short(value.get("page_id"), 128)
    if source_id is None or (source_id and not source_id.strip()) or not page_id or not page_id.strip():
        return None
    page_title = value.get("page_title")
    sample_alias = value.get("sample_alias")
    if not isinstance(page_title, str) or len(page_title) > 300:
        return None
    if not isinstance(sample_alias, str) or len(sample_alias) > 200:
        return None
    scope = value.get("data_scope_id")
    if scope is not None and (not isinstance(scope, str) or len(scope) > 300):
        return None
    pinned = _stamp(value.get("pinned_at"))
    if pinned is None:
        return None
    return {"source_id": source_id.strip(), "page_id": page_id.strip(),
            "page_title": page_title.strip(), "sample_alias": sample_alias.strip(),
            "data_scope_id": None if scope is None else scope,
            "pinned_at": pinned}


def _task(value):
    """A bounded JSON-safe task record, compacting settled records before dropping anything."""
    if not isinstance(value, dict):
        return None
    try:
        clean = json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(clean, dict):
        return None
    if len(json.dumps(clean, ensure_ascii=False).encode()) <= _MAX_RESULT:
        return clean
    # Compact settled operations and older verbose evidence first; NEVER drop
    # unresolved intents, unknown/in_progress/partial operations, or open questions.
    ops = clean.get("operations")
    if isinstance(ops, list):
        protected = [
            o for o in ops
            if isinstance(o, dict) and str(o.get("state") or "") in ("in_progress", "unknown", "partial")
        ]
        settled = [
            o for o in ops
            if isinstance(o, dict) and str(o.get("state") or "") not in ("in_progress", "unknown", "partial")
        ]
        for o in settled:
            o.pop("before_pages", None)
        while settled and len(json.dumps({**clean, "operations": protected + settled}, ensure_ascii=False).encode()) > _MAX_RESULT:
            settled.pop(0)
        clean["operations"] = protected + settled
    evidence = clean.get("evidence")
    while isinstance(evidence, list) and len(evidence) > 16 and len(json.dumps(clean, ensure_ascii=False).encode()) > _MAX_RESULT:
        evidence.pop(0)
    errors = clean.get("errors")
    while isinstance(errors, list) and len(errors) > 8 and len(json.dumps(clean, ensure_ascii=False).encode()) > _MAX_RESULT:
        errors.pop(0)
    if len(json.dumps(clean, ensure_ascii=False).encode()) > _MAX_RESULT:
        return None
    return clean


def _legacy_reply_finished(task, entries, turns):
    """Older writers saved the completed turn before transitioning running → done."""
    if (not task or task.get("state") != "running" or "phase" in task
            or task.get("builtin") or task.get("stop_code") or task.get("open_questions")
            or not entries or not turns or entries[-1].get("kind") != "assistant"
            or not entries[-1].get("text", "").strip()):
        return False
    requests = turns[-1].get("requests") or []
    if not requests:
        return False
    last = requests[-1]
    if last.get("finish_reason") != "stop" or last.get("error") or last.get("tool_calls") != 0:
        return False
    # Require the reply and request to belong to this task, not an earlier turn.
    updated, ended, replied = map(_stamp, (task.get("updated"), last.get("ended"), entries[-1].get("time")))
    if None in (updated, ended, replied) or not (0 < updated <= ended <= replied):
        return False
    background = task.get("background", {})
    pending = task.get("pending", [])
    # A rejected reload produced no write. Keep unresolved writes recoverable.
    return (isinstance(background, dict) and all(
        isinstance(job, dict) and job.get("state") == "succeeded" for job in background.values()
    ) and isinstance(pending, list) and all(
        isinstance(item, dict) and item.get("status") == "unverified"
        and item.get("error_code") == "plugin_not_loaded" for item in pending
    ))


@dataclass
class Session:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    title: str = "新对话"
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    tokens: int = 0           # billed tokens of the whole session
    context_tokens: int = 0   # prompt plus completion of the latest request
    messages: list = field(default_factory=list)
    entries: list = field(default_factory=list)
    turns: list = field(default_factory=list)    # one observation record per finished turn
    prompts: dict = field(default_factory=dict)  # system prompt text by fingerprint
    work_mode: str = "analysis"
    project_id: str = ""                      # bound plugin project in authoring mode
    task: dict | None = None                   # TaskRecord.to_dict() snapshot
    target: dict | None = None                 # pinned 处理对象 (source/page ids + labels)
    recipient_key: str = ""                    # digest of (provider_id, canonical_endpoint); never full URL
    saved: bool = False
    recipient_contexts: dict = field(default_factory=dict)
    archived: bool = False
    # UI-only, intentionally absent from to_dict, model history and feedback.
    save_warning: str = field(default="", repr=False, compare=False)
    storage_notice: str = field(default="", repr=False, compare=False)

    def task_execution_plan(self):
        """Recover task context only, never pending calls or operation permissions."""
        task = self.task or {}
        if not self.recipient_key or not task.get("id") or task.get("session_id") != self.id:
            return None
        for entry in reversed(self.entries):
            if entry.get("kind") == "plan":
                # A newer card without a matching settlement supersedes earlier versions.
                return None
            if entry.get("kind") != "tool" or entry.get("name") != "present_plan":
                continue
            result = entry.get("result")
            if (entry.get("origin") != "agent" or entry.get("task_id") != task["id"]
                    or entry.get("recipient_key") != self.recipient_key
                    or not isinstance(result, dict) or result.get("ok") is not True
                    or result.get("approved") is not True):
                return None
            plan = result.get("plan")
            if isinstance(plan, dict) and isinstance(plan.get("steps"), list) and plan.get("goal"):
                return dict(plan)
            return None
        return None

    def pending_question(self):
        """Only the unresolved ask_user at the current task's tail may be resumed."""
        task = self.task or {}
        if (task.get("state") not in ("waiting_answer", "running", "paused", "done")
                or task.get("session_id") != self.id or not task.get("id")):
            return None
        for entry in reversed(self.entries):
            if entry.get("kind") == "notice" and entry.get("code") in (
                    "waiting_question", "answer_supplement", "paused", "resumed"):
                continue
            if (entry.get("kind") != "question" or entry.get("status") != "open"
                    or not isinstance(entry.get("card_id"), str) or not entry["card_id"]
                    or not entry.get("call_id")):
                return None
            if "task_id" in entry:
                if (entry["task_id"] != task["id"] or entry.get("recipient_key") != self.recipient_key
                        or task["state"] == "done"):
                    return None
            else:
                # Older builds could record goal completion before a later question.
                # Do not reactivate a historical card predating this task or its end.
                created = _stamp(task.get("created"))
                asked = _stamp(entry.get("time"))
                if not created or not asked or asked < created:
                    return None
                if task["state"] == "done":
                    finished = _stamp(task.get("updated"))
                    if not finished or asked <= finished:
                        return None
                if self.recipient_contexts:
                    return None
            # Older question cards omitted false flags. Normalize only the live copy.
            try:
                questions = []
                for item in entry.get("questions", ()):
                    question = {"allow_text": False, **item}
                    question["options"] = [{"recommended": False, **opt} for opt in item["options"]]
                    questions.append(question)
                TOOLS["ask_user"].validate({"questions": questions})
            except (Rejected, KeyError, ValueError, TypeError):
                return None
            return {**entry, "questions": questions}
        return None

    def summary(self):
        """List metadata only. Do not retain messages, tool results or task evidence here."""
        task = self.task or {}
        return {
            "session_id": self.id, "title": self.title, "work_mode": self.work_mode,
            "project_id": self.project_id, "inferred_project_id": infer_session_project_id(self),
            "archived": self.archived, "target": self.target, "updated": self.updated,
            "tokens": int(self.tokens or 0), "context_tokens": int(self.context_tokens or 0),
            "state": task.get("state"), "phase": task.get("phase", ""),
            "stop_code": task.get("stop_code", ""), "next_action": task.get("next_action", ""),
            "has_task": task.get("state") not in ("done", "stopped", None),
        }

    def select_recipient(self, key):
        """Keep the visible timeline shared, but never mix model inputs."""
        if key == self.recipient_key:
            return
        if self.recipient_key:
            self.recipient_contexts[self.recipient_key] = {
                "messages": self.messages, "task": self.task, "project_id": self.project_id,
                "target": self.target, "context_tokens": self.context_tokens,
            }
        context = self.recipient_contexts.pop(key, {})
        self.messages = context.get("messages", [])
        self.task = context.get("task")
        self.project_id = context.get("project_id", "")
        self.target = context.get("target")
        self.context_tokens = context.get("context_tokens", 0)
        self.recipient_key = key


    def to_dict(self):
        return {"version": VERSION, "id": self.id, "title": self.title, "created": self.created,
                "archived": self.archived, "updated": self.updated, "tokens": self.tokens, "context_tokens": self.context_tokens,
                "messages": self.messages, "entries": self.entries, "turns": self.turns,
                "prompts": self.prompts, "work_mode": self.work_mode,
                "project_id": self.project_id, "task": self.task, "target": self.target,
                "recipient_key": self.recipient_key, "recipient_contexts": self.recipient_contexts}

    @classmethod
    def from_dict(cls, data, session_id):
        if (not isinstance(data, dict) or data.get("id") != session_id or not _ID.fullmatch(session_id)
                or not isinstance(data.get("title"), str) or not data["title"].strip()):
            raise ValueError("Invalid session")
        session = cls(id=session_id, title=data["title"].strip()[:60])
        for name in ("created", "updated"):
            value = data.get(name)
            setattr(session, name, float(value) if isinstance(value, (int, float)) else session.created)
        for name in ("tokens", "context_tokens"):
            value = data.get(name)
            setattr(session, name, int(value) if isinstance(value, int) and value >= 0 else 0)
        raw = data.get("messages")
        session.messages = clean_history(raw) if isinstance(raw, list) else []
        raw = data.get("entries")
        entries = [_entry(entry) for entry in raw] if isinstance(raw, list) else []
        session.entries = [entry for entry in entries if entry is not None]
        raw = data.get("turns")
        turns = [_turn(turn) for turn in raw] if isinstance(raw, list) else []
        session.turns = [turn for turn in turns if turn is not None]
        session.prompts = _prompts(data.get("prompts"))
        mode = data.get("work_mode")
        session.work_mode = mode if mode in ("analysis", "authoring") else "analysis"
        project = data.get("project_id")
        session.project_id = project if isinstance(project, str) and PLUGIN_ID_PATTERN.fullmatch(project) else ""
        session.archived = data.get("archived") is True
        session.task = _task(data.get("task"))
        if _legacy_reply_finished(session.task, session.entries, session.turns):
            session.task.update(state="done", reason="本轮回复已结束")
        session.target = _target(data.get("target"))
        rkey = data.get("recipient_key")
        session.recipient_key = rkey if isinstance(rkey, str) and re.fullmatch(r"[0-9a-f]{16,64}", rkey) else ""
        contexts = data.get("recipient_contexts")
        if isinstance(contexts, dict):
            for key, value in contexts.items():
                if (not re.fullmatch(r"[0-9a-f]{16,64}", key) or key == session.recipient_key
                        or not isinstance(value, dict)):
                    continue
                messages = value.get("messages")
                project = value.get("project_id")
                tokens = value.get("context_tokens")
                session.recipient_contexts[key] = {
                    "messages": clean_history(messages) if isinstance(messages, list) else [],
                    "task": _task(value.get("task")), "target": _target(value.get("target")),
                    "project_id": project if isinstance(project, str) and PLUGIN_ID_PATTERN.fullmatch(project) else "",
                    "context_tokens": tokens if _count(tokens) else 0,
                }
        session.saved = True
        if session.pending_question() is not None:
            session.task["state"] = "waiting_answer"
        return session


class SessionStore:
    """One JSON file per session, written atomically, unreadable files left alone."""

    def __init__(self, root=None, *, check_storage=False, check_data=None):
        self.root = Path(root) if root is not None else default_root()
        self._check_data = check_data
        self._summary_cache = {}
        self._roots = [self.root]
        self._owners = {}
        self._new_root = self.root
        self.startup_warning = ""
        if check_storage:
            self._check_storage()

    @staticmethod
    def probe(root: Path):
        """Check creation, replacement and readback without creating a conversation."""
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        source, target = (root / f"{uuid.uuid4().hex}.tmp" for _ in range(2))
        with ExitStack() as cleanup:
            for path, content in ((source, b"{}"), (target, b"")):
                with path.open("xb") as handle:
                    cleanup.callback(path.unlink, missing_ok=True)
                    handle.write(content)
            os.replace(source, target)
            if target.read_bytes() != b"{}":
                raise OSError("会话写入校验失败")

    def _check_storage(self):
        # Always discover earlier recovery sessions, even if the main directory
        # is writable again. Never switch an already persisted session's owner.
        sibling = self.root.with_name("sessions-recovery")
        try:
            if not sibling.is_symlink() and not getattr(sibling, "is_junction", lambda: False)():
                self._roots.append(sibling)
        except OSError:
            pass
        try:
            self._check_root(self.root)
            self.probe(self.root)
        except OSError as exc:
            if sibling in self._roots and (isinstance(exc, PermissionError) or exc.errno == errno.EROFS):
                try:
                    self._check_root(sibling)
                    self.probe(sibling)
                except OSError:
                    pass
                else:
                    self._new_root = sibling
                    return
            self.startup_warning = f"{describe_save_failure(exc)}。请在开始前重试保存或另选个人目录。"

    def _check_root(self, root):
        # A separately selected recovery folder stays usable when the primary disk is offline.
        if self._check_data and root in (self.root, self.root.with_name("sessions-recovery")):
            try:
                self._check_data()
            except ValueError as exc:
                raise OSError("用户数据位置已变更，请重新定位。") from exc

    def save_in_recovery_folder(self, session, folder):
        """A user choice in the dialog, scoped to new sessions in this process."""
        if session.saved or not folder or not Path(folder).is_absolute():
            raise ValueError("请为尚未保存的会话选择个人目录")
        base = Path(folder) / "BandScope-Recovery"
        target = base / "plugin-data" / "builtin.agent" / "sessions"
        try:
            base.mkdir(mode=0o700, exist_ok=True)
            self.probe(target)
            if session.id in self._owners or (target / (session.id + ".json")).exists():
                raise FileExistsError("目标已有同名会话")
            self._save_at(session, target)
        except Exception as exc:
            session.save_warning = f"备用目录保存失败。{describe_save_failure(exc)}。关闭前请导出会话。"
            raise
        if target not in self._roots:
            self._roots.append(target)
        self._new_root = target
        self.startup_warning = ""

    def _files(self, exclude):
        seen = set(exclude)
        for root in self._roots:
            try:
                with os.scandir(root) as files:
                    for entry in files:
                        sid, ext = os.path.splitext(entry.name)
                        if ext != ".json" or sid in seen or not _ID.fullmatch(sid):
                            continue
                        if self._owners.get(sid, root) != root:
                            continue
                        try:
                            stat = entry.stat()
                        except OSError:
                            continue
                        seen.add(sid)
                        yield sid, (root, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
            except OSError:
                # An inaccessible primary must not hide a usable recovery directory.
                continue

    def disk_summaries(self, exclude):
        """Refresh only changed files outside the live session set."""
        cache = {}
        for sid, stamp in self._files(exclude):
            previous, summary = self._summary_cache.get(sid, (None, None))
            if previous != stamp:
                session = self.load(sid)
                if session is None:
                    continue
                summary = session.summary()
            cache[sid] = stamp, summary
        self._summary_cache = cache
        return [dict(summary) for _, summary in cache.values()]

    def _path(self, session_id, root=None):
        if not _ID.fullmatch(session_id):
            raise ValueError("Invalid session id")
        name = session_id + ".json"
        if root is None:
            root = self._owners.get(session_id)
        if root is None:
            for candidate in self._roots:
                try:
                    if (candidate / name).is_file():
                        return candidate / name
                except OSError:
                    continue
            root = self._new_root
        return root / name

    def _record_owner(self, session, root):
        self._owners[session.id] = root
        session.storage_notice = "" if root == self.root else f"本会话保存在备用目录 {root}"

    def load(self, session_id):
        path = self._path(session_id)
        try:
            if path.stat().st_size > _MAX_FILE:
                return None
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, RecursionError):
            return None
        try:
            session = Session.from_dict(data, session_id)
        except ValueError:
            return None
        self._record_owner(session, path.parent)
        return session

    def list(self):
        """Every readable session, most recently updated first."""
        sessions = []
        for sid, _ in self._files(()):
            session = self.load(sid)
            if session is not None:
                sessions.append(session)
        return sorted(sessions, key=lambda session: session.updated, reverse=True)

    def save(self, session):
        try:
            self._save_at(session, self._owners.get(session.id) if session.saved else self._new_root)
        except Exception as exc:
            session.save_warning = f"本次会话变更未保存。{describe_save_failure(exc)}。关闭前请导出会话。"
            raise

    def _save_at(self, session, root):
        path = self._path(session.id, root)
        self._check_root(path.parent)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        created = False
        try:
            data = session.to_dict()
            data["recipient_contexts"] = dict(session.recipient_contexts)
            with open(temporary, "x", encoding="utf-8") as handle:
                created = True
                while True:
                    json.dump(data, handle, ensure_ascii=False, allow_nan=False, default=_plain)
                    handle.flush()
                    if handle.tell() <= _MAX_FILE:
                        break
                    # Omit archived provider caches first. Preserve the last readable file.
                    if not data["recipient_contexts"]:
                        raise SessionTooLargeError("会话超过保存上限，请导出会话后新建对话。")
                    data["recipient_contexts"].pop(next(iter(data["recipient_contexts"])))
                    handle.seek(0)
                    handle.truncate()
            self._check_root(path.parent)
            os.replace(temporary, path)
            created = False
        finally:
            if created:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self._record_owner(session, path.parent)
        if path.parent == self._new_root:
            self.startup_warning = ""
        session.save_warning = ""
        self._summary_cache.pop(session.id, None)
        session.saved = True

    def delete(self, session_id):
        self._summary_cache.pop(session_id, None)
        path = self._path(session_id)
        self._check_root(path.parent)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        self._owners.pop(session_id, None)

    def search(self, text):
        """Sessions whose title, transcript or replayed history contains text."""
        needle = text.strip().lower()
        if not needle:
            return self.list()
        found = []
        for session in self.list():
            haystack = [session.title]
            haystack += [entry.get("text", "") for entry in session.entries]
            haystack += [entry.get("name", "") for entry in session.entries]
            haystack += [message["content"] for message in session.messages]
            if any(needle in part.lower() for part in haystack):
                found.append(session)
        return found
