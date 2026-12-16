"""Conversation sessions on disk: model history, transcript entries and usage.

A session keeps the replayable ``messages``, the visible ``entries`` (user, reply,
reasoning, tool call, notice, approval) that context compaction never trims, one
``turns`` observation per finished turn and the system prompts those turns used.
Files are plain JSON under the user profile.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from bandscope.builtin.agent.tools import LIBRARY_TOOLS, TOOLS
from bandscope.app_metadata import APP_NAME

VERSION = 1
_ID = re.compile(r"[0-9a-f]{32}")
_PROJECT_ID = re.compile(r"[a-z][a-z0-9_-]{1,47}")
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


def _non_replayable(name):
    """Interaction and retired tools stay visible as history but are never replayed."""
    if name in LIBRARY_TOOLS:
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
                   "images": _count, "finish_reason": _within(32), "error": _within(64)}
_COMPACTION_FIELDS = {"time": _is_finite, "replaced": _count, "summarized": lambda v: isinstance(v, bool),
                      "summary_tokens": _count}
_TURN_FIELDS = {
    "index": _count, "started": _is_finite, "ended": _is_finite, "actor": _within(16),
    "endpoint_host": _within(120), "model": _within(120), "effort": _within(16),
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
    source_id = _short(value.get("source_id"), 128)
    page_id = _short(value.get("page_id"), 128)
    if not source_id or not source_id.strip() or not page_id or not page_id.strip():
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
    """A bounded JSON-safe task record, or None when absent or unusable."""
    if not isinstance(value, dict):
        return None
    try:
        clean = json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(clean, dict):
        return None
    if len(json.dumps(clean, ensure_ascii=False).encode()) > _MAX_RESULT:
        return None
    return clean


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
    saved: bool = False

    def to_dict(self):
        return {"version": VERSION, "id": self.id, "title": self.title, "created": self.created,
                "updated": self.updated, "tokens": self.tokens, "context_tokens": self.context_tokens,
                "messages": self.messages, "entries": self.entries, "turns": self.turns,
                "prompts": self.prompts, "work_mode": self.work_mode,
                "project_id": self.project_id, "task": self.task, "target": self.target}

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
        session.project_id = project if isinstance(project, str) and _PROJECT_ID.fullmatch(project) else ""
        session.task = _task(data.get("task"))
        session.target = _target(data.get("target"))
        session.saved = True
        return session


class SessionStore:
    """One JSON file per session, written atomically, unreadable files left alone."""

    def __init__(self, root=None):
        self.root = Path(root) if root is not None else default_root()

    def _path(self, session_id):
        if not _ID.fullmatch(session_id):
            raise ValueError("Invalid session id")
        return self.root / (session_id + ".json")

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
            return Session.from_dict(data, session_id)
        except ValueError:
            return None

    def list(self):
        """Every readable session, most recently updated first."""
        sessions = []
        if self.root.is_dir():
            for path in self.root.glob("*.json"):
                if _ID.fullmatch(path.stem):
                    session = self.load(path.stem)
                    if session is not None:
                        sessions.append(session)
        return sorted(sessions, key=lambda session: session.updated, reverse=True)

    def save(self, session):
        path = self._path(session.id)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(session.to_dict(), handle, ensure_ascii=False, allow_nan=False, default=_plain)
        os.replace(temporary, path)
        session.saved = True

    def delete(self, session_id):
        try:
            self._path(session_id).unlink()
        except FileNotFoundError:
            pass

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
