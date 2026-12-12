"""Conversation sessions on disk: model history, transcript entries and usage.

A session keeps two lists. ``messages`` is what later turns replay to the model
and only ever holds a sequence a Chat Completions service accepts. ``entries``
is the visible transcript (user, reply, reasoning, tool call, notice) and is never
trimmed by context compaction. Files are plain JSON under the user profile.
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

from bandscope.app_metadata import APP_NAME

VERSION = 1
_ID = re.compile(r"[0-9a-f]{32}")
_KINDS = ("user", "assistant", "reasoning", "tool", "notice", "approval")
_MAX_FILE = 16 * 1024 * 1024
_MAX_TEXT = 2 * 1024 * 1024
_MAX_RESULT = 400 * 1024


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


def replayable(messages):
    """Longest prefix that a service accepts again: every tool call keeps its results."""
    out, index = [], 0
    while index < len(messages):
        message = messages[index]
        calls = message.get("tool_calls") if message["role"] == "assistant" else None
        if calls:
            ids = [call["id"] for call in calls]
            results = messages[index + 1:index + 1 + len(ids)]
            if len(results) < len(ids) or any(
                    result["role"] != "tool" or result["tool_call_id"] != call_id
                    for result, call_id in zip(results, ids)):
                break
            out.append(message)
            out.extend(results)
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


def tool_entry(name, args, result, summary="", origin="agent", time=0.0):
    """Transcript entry for one tool call; oversized results keep only their size."""
    safe = _jsonable(result)
    size = len(json.dumps(safe, ensure_ascii=False).encode())
    if size > _MAX_RESULT:
        safe = {"truncated": True, "bytes": size}
    return {"kind": "tool", "name": name, "args": _jsonable(args), "result": safe,
            "summary": summary, "origin": origin if origin in ("agent", "mcp") else "agent",
            "time": time}


def _entry(entry):
    if not isinstance(entry, dict) or entry.get("kind") not in _KINDS:
        return None
    kind = entry["kind"]
    if kind in ("user", "assistant", "reasoning", "notice"):
        text = entry.get("text")
        return {"kind": kind, "text": text} if isinstance(text, str) and len(text) <= _MAX_TEXT else None
    if not isinstance(entry.get("name"), str) or not entry["name"]:
        return None
    try:
        args = json.loads(json.dumps(entry.get("args", {}), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if kind == "approval":
        if not isinstance(entry.get("approved"), bool):
            return None
        return {"kind": kind, "name": entry["name"], "args": args, "approved": entry["approved"]}
    try:
        result = json.loads(json.dumps(entry.get("result", {}), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None
    if len(json.dumps(result, ensure_ascii=False).encode()) > _MAX_RESULT:
        result = {"truncated": True, "bytes": len(json.dumps(result, ensure_ascii=False).encode())}
    stamp = entry.get("time")
    return {"kind": "tool", "name": entry["name"], "args": args, "result": result,
            "summary": entry.get("summary") if isinstance(entry.get("summary"), str) else "",
            "origin": entry.get("origin") if entry.get("origin") in ("agent", "mcp") else "agent",
            "time": stamp if isinstance(stamp, (int, float)) else 0.0}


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
    saved: bool = False

    def to_dict(self):
        return {"version": VERSION, "id": self.id, "title": self.title, "created": self.created,
                "updated": self.updated, "tokens": self.tokens, "context_tokens": self.context_tokens,
                "messages": self.messages, "entries": self.entries}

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
