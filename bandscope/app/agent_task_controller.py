"""Window-level Agent task controller (no Qt imports).

One foreground task per window. The controller schedules model requests in worker
threads, executes tool calls on the GUI thread (tick), owns the session grant,
cards, queued appends, clarification, plan/goal tracking, Skill previews and
restart continuation. The view is a pure renderer over listener events and
snapshot().
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path

from bandscope.agent import policy
from bandscope.agent.deepseek import Turn
from bandscope.agent.recovery import fingerprint
from bandscope.agent.sessions import Session, SessionStore, auto_title, clean_history, jsonable, tool_entry
from bandscope.agent.skills import SkillError, SkillStore
from bandscope.agent.task_state import (
    BLOCKED_CRITERION, CRITERION_STATES, DONE, PAUSED, PASSED, PENDING, PREPARING, RUNNING,
    STATE_LABELS, STATES, STOPPED, TRANSITIONS, WAITING_ANSWER, WAITING_BACKGROUND,
    WAITING_PERMISSION, WAITING_PLAN, Criterion, TaskRecord, is_progress, transition,
)
from bandscope.agent.tools import TOOLS, Rejected, failure, is_write, toolset
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession

SEGMENT_SECONDS = 300.0
MAX_APPENDS = 8
RESERVED_PATH_OPTIONS = ("switch_to_authoring", "oneshot_code", "manual_input")
ACTIVE_STATES = (PREPARING, RUNNING, WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN,
                 WAITING_BACKGROUND)
FINAL_STATES = (DONE, STOPPED)
ENTRY_CARD_KINDS = {
    "question": "question", "plan": "plan", "goal": "goal", "permission": "permission",
    "plugin": "plugin", "skill_preview": "skill", "choice": "choice",
}
CARD_ENTRY_KINDS = {v: k for k, v in ENTRY_CARD_KINDS.items()}
CARD_ENTRY_KINDS["skill"] = "skill_preview"
_PATH_IDS = frozenset(RESERVED_PATH_OPTIONS)
_PROJECT_TOOL_NAMES = (
    "query_plugin_api", "list_projects", "find_project", "read_project_file",
    "write_project_file", "delete_project_file", "diff_project", "check_project",
    "test_project", "load_project", "reload_project",
    "list_plugin_actions", "describe_plugin_action", "run_plugin_action",
)
_PLUGIN_ID = re.compile(r"[a-z][a-z0-9_-]{1,47}")
_SAVE_REQUEST = re.compile(
    r"(?:(?:请|帮我|麻烦)?(?:把|将).{0,120}?(?:保存|存|制作|创建|生成|整理|记录).{0,16}?"
    r"(?:为|成|作|作为)?\s*(?:一个|一份|个)?\s*(?:Skill|技能))"
    r"|(?:(?:请|帮我|麻烦)?(?:保存|创建|生成|制作).{0,12}?(?:为|成)?\s*(?:一个|一份|个)?\s*(?:Skill|技能))"
    r"|(?:(?:请|帮我|麻烦)?(?:存|保存)(?:为|成|作|作为)\s*(?:一个|一份|个)?\s*(?:Skill|技能))"
    r"|(?:\bsave\b.{0,80}\bas\s+a?\s*skill\b)"
    r"|(?:\bcreate\b.{0,40}\ba?\s*skill\b)",
    re.I,
)
_HOW_TO_SAVE = re.compile(
    r"怎么(?:样)?(?:保存|存|做|创建|生成|操作|设置|弄)|如何(?:保存|存|做|创建|生成|操作|设置)"
    r"|怎样(?:保存|存|做|创建|生成|操作)|能不能(?:保存|存)|可以(?:保存|存)吗"
    r"|步骤是什么|方法是什么|\bhow\s+(?:do\s+i|to|can\s+i)\s+(?:save|create)\b"
    r"|\bwhat\s+is\s+a?\s*skill\b",
    re.I,
)
#: Interrogative wording anywhere in the message means it asks about saving, not a save request.
_INTERROGATIVE_SAVE = re.compile(
    r"怎么|如何|怎样|为什么|能不能|可以吗|在哪里|在哪|吗|[?？]",
    re.I,
)
_EXPLICIT_AUTHORING = re.compile(
    r"(?:切换?到|进入)\s*插件制作|^\s*(?:请)?用?\s*插件制作"
    r"|(?:把|将).{0,80}?(?:做成|制作成|开发成|转成|转为)\s*(?:一个|个)?\s*(?:BandScope\s*)?插件",
    re.I,
)
_EXPLICIT_ONESHOT = re.compile(
    r"(?:用|写|运行|采用)\s*(?:一次性|临时)(?:的)?\s*(?:代码|脚本|计算)|一次性代码|一次性计算",
    re.I,
)
_PROGRESS_ONLY = re.compile(
    r"^(?:现在|目前|当前)?(?:的)?(?:进展|进度|状态|情况|结果|任务)(?:如何了?|怎么样?|怎样|到哪(?:里|儿)?(?:了|一步)?|呢|？|\?)*$"
    r"|^(?:现在|目前|当前)?(?:做|进行|执行)?到哪(?:里|儿)?(?:了|一步)?[？?]?$"
    r"|^(?:还差|还剩)(?:什么|多少|哪些)?[？?]?$"
    r"|^(?:现在|目前|当前)?怎么样了?[？?]?$"
    r"|^(?:进展|进度)?(?:如何|怎么样|怎样)[？?]?$"
    r"|^(?:how\s+(?:is\s+it\s+going|far\s+along)|progress\??|status\??|done\s+yet\??)$",
    re.I,
)
_FORBIDDEN_EVIDENCE = frozenset({
    "已完成", "完成", "done", "completed", "complete", "请求已发出", "请求已发送",
    "requestsent", "后台任务已启动", "后台已启动", "后台已启动", "backgroundtaskstarted",
    "backgroundstarted", "代码已写完", "code written".replace(" ", ""), "codewritten",
    "已启动", "started", "已写好", "written", "已发送", "sent",
})
_JSON_LIMIT = 200_000

CONCISE_RETRY_NOTE = ("请简洁作答：减少说明性文字，直接给出下一步工具调用或简短结论；"
                      "代码只放在工具参数里，不要粘贴到回复正文。")


def _now():
    return time.time()


def _message_id(text, stamp):
    raw = (str(stamp) + ":" + str(text)).encode("utf-8")
    return "msg-" + hashlib.sha1(raw).hexdigest()[:16]


def _digest_of(value):
    try:
        blob = json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr,
                          allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        blob = repr(value)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _safe_json(value, limit=_JSON_LIMIT):
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(text.encode("utf-8")) > limit:
            return {"truncated": True, "bytes": len(text.encode("utf-8"))}
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return {"truncated": True}


def _file_sha256(path):
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 128), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


class TaskController:
    """Owns one window's foreground Agent task, its grant, cards and persistence."""

    def __init__(self, window, config, *, store=None, listener=None, clock=None, transport=None):
        self.window = window
        self.config = config
        self.store = store if store is not None else getattr(config, "sessions", None) or SessionStore()
        self.listener = listener
        self.clock = clock
        self.transport = transport
        # Optional host hooks (headless tests or a window that wants native prompts).
        self.confirm = None          # callable(name, args) -> bool (synchronous confirmation)
        self.approve_image = None    # callable(png, page) -> bool
        self.show_preview = None     # callable(png_or_none, receipt)
        self.project_host = None     # injectable ProjectHost (tests); otherwise lazily built
        self._project_host_absent = False
        self._skill_store = getattr(config, "skill_store", None) or getattr(window, "skill_store", None)
        self.closed = False
        # Window-level state.
        self.policy = getattr(config, "policy", policy.DEFAULT_LEVEL)
        if self.policy not in policy.LEVELS:
            self.policy = policy.DEFAULT_LEVEL
        self.selected_sources = set()
        self._config_directory_seen = None
        self._config_chat_only_seen = bool(getattr(config, "chat_only", False))
        self._directory = None
        try:
            self._directory = self._directory_path()
        except Exception:
            self._directory = None
        self._effort = getattr(config, "effort", "max") or "max"
        # Session / selection state.
        self.session = None
        self.work_mode = "analysis"
        self.builtin = None
        self.skills = []
        self.project_id = ""
        self.task = None
        self._restorable_pending = False
        self._restore_choice_cards = {}
        self._restore_differences = []
        # Runtime state.
        self._task_token = 0
        self._grant = None
        self._last_grant = None
        self._memory = None
        self._turn = None
        self._turn_index = 0
        self._turn_base_tokens = 0
        self._request = None
        self._need_request = False
        self._segment_started_clock = None
        self._segment_start_task = None
        self._wait_started = None       # (clock, mono)
        self._paused_from = None
        self._paused_at = None
        self._queued_appends = []
        self._held_calls = deque()
        self._held_prepared = True
        self._parked = None
        self._awaiting = None           # open interaction call: question/plan/path-choice
        self._open_question = None
        self._open_plan = None
        self._open_choice = None
        self._plan_record = None
        self._plan_version = 0
        self._goal_card_id = None
        self._question_supplement = {}
        self._pending_permission = None
        self._permission_cards = {}
        self._choice_cards = {}
        self._skill_cards = {}
        self._plugin_records = {}
        self._cards = {}
        self._waiting_background = None
        self._background_wait_since = None
        self._pending_reply_text = None
        self._resume_prompt = None
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._plan_no_card_retry = False
        self._pending_compactions = []
        self._recompose_turn = False
        self._oneshot_enabled = False
        self._oneshot_runner = None
        self._oneshot_available_fn = None
        self._path_failure = None
        self._path_failure_card = None
        self._described_targets = {}
        self._cancel_event = threading.Event()
        self._mcp_sessions = []
        self._intent_seq = 0
        self._last_saved_state = None
        self._suppress_state = 0

    # ------------------------------------------------------------------ utilities

    def _mono(self):
        clock = self.clock
        if clock is None:
            return time.monotonic()
        if callable(clock):
            return float(clock())
        for name in ("monotonic", "now", "time"):
            fn = getattr(clock, name, None)
            if callable(fn):
                return float(fn())
        raise TypeError("clock must be callable or provide monotonic()")

    def _mono_real(self):
        return time.monotonic()

    def _emit(self, event):
        listener = self.listener
        if callable(listener):
            listener(event)

    def _notice(self, text, code=""):
        text = str(text)
        code = str(code or "")[:64]
        entry = {"kind": "notice", "text": text, "code": code, "time": _now(),
                 "turn": self._turn_index}
        session = self._ensure_session()
        session.entries.append(entry)
        self._emit({"type": "entry", "entry": entry})
        self._emit({"type": "notice", "text": text, "code": code})
        if not self.closed:
            self._save_session(emit=False)

    def _emit_state(self):
        if self._suppress_state:
            return
        self._emit({"type": "state", "snapshot": self.snapshot()})

    def _directory_path(self):
        raw = getattr(self.config, "directory", None)
        if not raw:
            return None
        try:
            return Path(raw).resolve(strict=True)
        except OSError:
            return None

    def _ensure_session(self):
        if self.session is None:
            self.session = Session()
            self.work_mode = self.session.work_mode if self.session.work_mode in ("analysis", "authoring") else "analysis"
            self.builtin = None
            self.skills = []
            self.project_id = getattr(self.session, "project_id", "") or ""
        return self.session

    def _skill_store_instance(self):
        if self._skill_store is None:
            self._skill_store = SkillStore()
        return self._skill_store

    def _project_host_instance(self):
        if self.project_host is not None:
            return self.project_host
        attached = getattr(self.window, "project_host", None)
        if attached is not None:
            self.project_host = attached
            return attached
        if self._project_host_absent:
            return None
        try:
            from bandscope.app.agent_projects import ProjectHost
            self.project_host = ProjectHost(self.window)
        except Exception:
            self.project_host = None
            self._project_host_absent = True
        return self.project_host

    def _plugin_actions(self):
        host = self.project_host or getattr(self.window, "project_host", None)
        if host is None:
            return ()
        host = self._project_host_instance()
        if host is None:
            return ()
        fn = getattr(host, "plugin_actions", None)
        if callable(fn):
            try:
                return tuple(fn() or ())
            except Exception:
                return ()
        return ()

    def _plugin_handlers(self):
        host = self._project_host_instance()
        if host is None:
            return {}
        merged = {}
        for attr in ("handlers", "plugin_handlers"):
            fn = getattr(host, attr, None)
            if callable(fn):
                try:
                    values = fn() or {}
                except Exception:
                    values = {}
                if isinstance(values, dict):
                    merged.update({k: v for k, v in values.items() if callable(v)})
        if not merged:
            run = getattr(host, "run_plugin_action", None)
            if callable(run):
                merged["run_plugin_action"] = run
        return merged

    def _project_handler_proxy(self, name):
        def handler(args):
            host = self._project_host_instance()
            if host is None:
                return failure("not_executed", reason="project_unavailable", executed=False)
            handlers = self._plugin_handlers()
            target = handlers.get(name)
            if not callable(target):
                return failure("not_executed", reason="handler_unavailable", executed=False)
            return target(args)
        return handler

    def _project_handlers(self):
        host = self.project_host or getattr(self.window, "project_host", None)
        if host is not None:
            return dict(self._plugin_handlers())
        return {name: self._project_handler_proxy(name) for name in _PROJECT_TOOL_NAMES}

    def _handlers(self):
        handlers = dict(self._project_handlers())
        if self._oneshot_enabled:
            handlers["run_oneshot_code"] = self._run_oneshot
        return handlers

    def _project_summary(self):
        pid = self.project_id
        if not pid:
            return None
        host = self._project_host_instance()
        data = None
        if host is not None and callable(getattr(host, "card_data", None)):
            try:
                data = host.card_data(pid)
            except Exception:
                data = None
        summary = {"project_id": pid, "name": "", "version": "", "digest": "", "status": ""}
        if isinstance(data, dict):
            summary["name"] = str(data.get("name") or "")
            summary["version"] = str(data.get("version") or "")
            summary["status"] = str(data.get("status") or "")
            for key in ("digest", "content_digest", "revision"):
                if data.get(key):
                    summary["digest"] = str(data.get(key))
                    break
        if not summary["digest"] and host is not None:
            for attr in ("digest",):
                fn = getattr(host, attr, None)
                if callable(fn):
                    try:
                        summary["digest"] = str(fn(pid) or "")
                    except Exception:
                        pass
            store = getattr(host, "store", None)
            if not summary["digest"] and store is not None and callable(getattr(store, "digest", None)):
                try:
                    summary["digest"] = str(store.digest(pid) or "")
                except Exception:
                    pass
        return summary

    # ------------------------------------------------------------------ snapshot

    def _plugin_snapshot(self):
        if not self.project_id:
            return None
        summary = self._project_summary()
        name = summary.get("name", "") if summary else ""
        version = summary.get("version", "") if summary else ""
        status = summary.get("status", "") if summary else ""
        if not name and not version and not status:
            status = "missing"
        return {"project_id": self.project_id, "name": name, "version": version,
                "status": status}

    def snapshot(self):
        session = self.session
        state = "idle"
        restorable = False
        if self.task is not None:
            state = self.task.state
            if state not in FINAL_STATES and (self._restorable_pending or state == PAUSED):
                if state in ACTIVE_STATES:
                    state = PAUSED
            if self._restorable_pending and state not in FINAL_STATES:
                restorable = {"goal": self.task.goal or self.task.reason or "未完成的任务",
                              "task_id": self.task.id, "state": self.task.state}
        pending_cards = []
        for cid, record in list(self._permission_cards.items()):
            if record.get("status") == "open":
                pending_cards.append(cid)
        if self.task is not None:
            perms = self.task.usage.get("pending_permissions") if isinstance(self.task.usage, dict) else None
            if isinstance(perms, list):
                for cid in perms:
                    rec = self._permission_cards.get(cid)
                    if rec is not None and rec.get("status") == "open" and cid not in pending_cards:
                        pending_cards.append(cid)
        for cid, card in self._cards.items():
            if not isinstance(card, dict):
                continue
            kind = card.get("kind")
            status = str(card.get("status") or "")
            if kind == "permission" and status == "open":
                if cid not in pending_cards:
                    pending_cards.append(cid)
            elif kind == "question" and status == "open":
                pending_cards.append(cid)
            elif kind == "plan" and status == "draft":
                pending_cards.append(cid)
            elif kind == "choice" and status == "open":
                pending_cards.append(cid)
            elif kind == "skill_preview" and status == "open":
                pending_cards.append(cid)
        pending_cards = list(OrderedDict.fromkeys(pending_cards))
        running = bool(self.task is not None and self.task.state in ACTIVE_STATES
                       and not self.closed)
        can_send = not self.closed and not self._restorable_pending
        can_stop = bool(self.task is not None and self.task.state not in FINAL_STATES
                        and not self._restorable_pending and not self.closed)
        context_tokens = int(getattr(session, "context_tokens", 0) or 0) if session else 0
        tokens = int(getattr(session, "tokens", 0) or 0) if session else 0
        window_tokens = getattr(self.config, "context_tokens", 1_000_000)
        usage = {"context_tokens": context_tokens, "tokens": tokens,
                 "context_window": window_tokens if isinstance(window_tokens, int) and window_tokens > 0 else 1_000_000,
                 "requests": int(self.task.usage.get("requests", 0)) if self.task and isinstance(self.task.usage, dict) else 0}
        snap = {
            "running": running,
            "state": state,
            "work_mode": self.work_mode,
            "policy": self.policy,
            "builtin": self.builtin,
            "skills": list(self.skills),
            "sources": sorted(self.selected_sources),
            "source_count": len(self.selected_sources),
            "usage": usage,
            "can_send": can_send,
            "can_stop": can_stop,
            "pending_cards": pending_cards,
            "restorable": restorable,
            "session_id": session.id if session else "",
            "title": session.title if session else "新对话",
            "tokens": tokens,
            "project": self._plugin_snapshot(),
        }
        return snap

    # ------------------------------------------------------------------ persistence

    def _mirror_to_view(self):
        session = self.session
        if session is None:
            return
        try:
            dialog = getattr(self.window, "agent_dialog", None)
        except Exception:
            dialog = None
        current = getattr(dialog, "current", None) if dialog is not None else None
        if current is None or getattr(current, "id", None) != session.id:
            return
        try:
            current.messages = session.messages
            current.task = session.task
            current.work_mode = session.work_mode
            current.tokens = session.tokens
            current.context_tokens = session.context_tokens
            current.project_id = session.project_id
            current.title = session.title
            current.saved = session.saved
        except Exception:
            pass

    def _session_title(self, session):
        dialog = getattr(self.window, "agent_dialog", None)
        current = getattr(dialog, "current", None) if dialog is not None else None
        candidates = []
        if current is not None and getattr(current, "id", None) == session.id:
            candidates.append(getattr(current, "title", ""))
        candidates.append(session.title or "")
        try:
            if getattr(session, "saved", False) or self.store is not None:
                existing = self.store.load(session.id)
                if existing is not None:
                    candidates.append(existing.title or "")
        except (OSError, ValueError, AttributeError):
            pass
        for title in candidates:
            if isinstance(title, str) and title.strip() and title.strip() != "新对话":
                return title.strip()[:60]
        return "新对话"

    def _entry_identity(self, entry):
        if not isinstance(entry, dict):
            return None
        kind = entry.get("kind")
        if kind == "user":
            # User messages are keyed by their stable id (derived from text and
            # time when an old session did not store one).
            return ("user", self._user_message_id(entry))
        return (kind, entry.get("time"), entry.get("text"), entry.get("name"), entry.get("id"))

    def _dedupe_entries(self, entries):
        seen = set()
        result = []
        for entry in entries or ():
            if not isinstance(entry, dict):
                continue
            key = self._entry_identity(entry)
            if key is not None and key[0] == "user":
                if key in seen:
                    continue
                seen.add(key)
            result.append(entry)
        return result

    def _merge_disk_entries(self, session):
        session.entries = self._dedupe_entries(session.entries)
        try:
            existing = self.store.load(session.id)
        except (OSError, ValueError, AttributeError):
            existing = None
        if existing is None or not existing.entries:
            return
        known = {self._entry_identity(entry) for entry in session.entries
                 if isinstance(entry, dict)}
        for entry in existing.entries:
            if not isinstance(entry, dict):
                continue
            key = self._entry_identity(entry)
            if key is None or key in known:
                continue
            if entry.get("kind") == "user" and not entry.get("id"):
                entry = dict(entry, id=self._user_message_id(entry))
            session.entries.append(entry)
            known.add(key)

    def _save_session(self, emit=True):
        if self.closed:
            return
        session = self._ensure_session()
        session.updated = time.time()
        session.work_mode = self.work_mode if self.work_mode in ("analysis", "authoring") else "analysis"
        session.project_id = self.project_id or ""
        session.task = _safe_json(self.task.to_dict()) if self.task is not None else None
        session.title = self._session_title(session)
        session.messages = [m for m in session.messages if isinstance(m, dict)]
        session.entries = [e for e in session.entries if isinstance(e, dict)]
        self._merge_disk_entries(session)
        try:
            self.store.save(session)
        except (OSError, ValueError, TypeError):
            pass
        self._mirror_to_view()
        if emit or not self.closed:
            self._emit_state()

    # ------------------------------------------------------------------ entries and cards

    def _record_entry(self, entry, *, save=True):
        session = self._ensure_session()
        entry = _safe_json(entry)
        if not isinstance(entry, dict):
            return None
        entry.setdefault("time", _now())
        if "turn" not in entry:
            entry["turn"] = self._turn_index
        session.entries.append(entry)
        self._emit({"type": "entry", "entry": entry})
        if save:
            self._save_session(emit=True)
        return entry

    def _user_message_id(self, entry):
        if isinstance(entry, dict) and entry.get("id"):
            return str(entry["id"])
        text = entry.get("text", "") if isinstance(entry, dict) else ""
        stamp = entry.get("time", 0.0) if isinstance(entry, dict) else 0.0
        return _message_id(text, stamp)

    def _user_messages(self):
        messages = []
        if self.session is None:
            return messages
        index = 0
        for entry in self.session.entries:
            if isinstance(entry, dict) and entry.get("kind") == "user":
                index += 1
                messages.append({"id": self._user_message_id(entry),
                                 "label": "u%d" % index,
                                 "text": entry.get("text", ""),
                                 "time": entry.get("time", 0.0),
                                 "turn": entry.get("turn")})
        return messages

    def _prompt_user_messages(self):
        items = self._user_messages()[-12:]
        out = []
        for item in items:
            text = " ".join(str(item.get("text") or "").split())
            if len(text) > 300:
                text = text[:300] + "…"
            out.append({"label": item.get("label") or "", "text": text})
        return out

    def _find_user_message(self, message_id):
        if not isinstance(message_id, str) or not message_id.strip():
            return None
        value = message_id.strip()
        for item in self._user_messages():
            if value == item["id"] or value.lower() == item["label"]:
                return item
        return None

    def _card_entry_kind(self, card_kind):
        return ENTRY_CARD_KINDS.get(card_kind, card_kind)

    def _emit_card(self, card):
        if not isinstance(card, dict) or not card.get("kind") or not card.get("id"):
            return
        card = _safe_json(card)
        card_id = str(card["id"])
        self._cards[card_id] = card
        session = self._ensure_session()
        entry_kind = self._card_entry_kind(card["kind"])
        found = None
        for entry in session.entries:
            if isinstance(entry, dict) and entry.get("kind") == entry_kind:
                inner = entry.get("card")
                if isinstance(inner, dict) and str(inner.get("id")) == card_id:
                    found = entry
                    break
                if entry.get("id") == card_id:
                    found = entry
                    break
        if found is None:
            entry = {"kind": entry_kind, "id": card_id, "card": card, "time": _now(),
                     "turn": self._turn_index}
            session.entries.append(entry)
        else:
            found["card"] = card
            found.setdefault("id", card_id)
        self._emit({"type": "card", "card": card})
        if self._suppress_state == 0:
            self._save_session(emit=False)
            self._emit_state()

    def _record_approval(self, name, approved, *, op_class="", policy_level="", details=None):
        args = {}
        if policy_level:
            args = {"policy": policy_level}
            if op_class:
                args["op_class"] = op_class
        if details:
            args.update(_safe_json(details))
        entry = {"kind": "approval", "name": str(name or "")[:64], "args": args,
                 "approved": bool(approved), "actor": "agent", "time": _now(),
                 "turn": self._turn_index}
        self._record_entry(entry)

    def _record_tool(self, name, args, result, *, call_id="", duration=0.0, summary=""):
        entry = tool_entry(name, args, result, summary or "", "agent", _now(),
                           call_id=call_id, duration=duration, turn=self._turn_index)
        self._record_entry(entry, save=False)
        return entry

    def _tool_summary(self, name, result):
        if not isinstance(result, dict):
            return ""
        if not result.get("ok"):
            code = result.get("error_code") or "failed"
            return str(code)
        text = str(result.get("summary") or "").strip()
        if text:
            return text[:120]
        if result.get("result_page_id"):
            return "结果页 " + str(result["result_page_id"])[:12]
        if result.get("filename"):
            return str(result["filename"])
        if result.get("image_id"):
            return "已生成图像"
        if name:
            return "完成"
        return ""

    # ------------------------------------------------------------------ session selection

    def _release_grant(self, end_turn=False):
        grant = self._grant
        self._grant = None
        if grant is not None:
            self._last_grant = grant
        self._turn = None
        self._request = None
        self._need_request = False
        self._held_calls.clear()
        self._held_prepared = True
        self._parked = None
        if grant is not None:
            try:
                grant.cancelled = lambda: True
                grant.revoke(end_turn=bool(end_turn))
            except Exception:
                pass

    def _reset_runtime(self):
        self._task_token += 1
        self._release_grant()
        self._memory = None
        self._turn = None
        self._turn_index = 0
        self._turn_base_tokens = 0
        self._request = None
        self._need_request = False
        self._segment_started_clock = None
        self._segment_start_task = None
        self._wait_started = None
        self._paused_from = None
        self._paused_at = None
        self._queued_appends = []
        self._held_calls.clear()
        self._held_prepared = True
        self._parked = None
        self._awaiting = None
        self._open_question = None
        self._open_plan = None
        self._open_choice = None
        self._plan_record = None
        self._plan_version = 0
        self._goal_card_id = None
        self._question_supplement = {}
        self._pending_permission = None
        self._permission_cards = {}
        self._choice_cards = {}
        self._plugin_records = {}
        self._cards = {}
        self._waiting_background = None
        self._background_wait_since = None
        self._pending_reply_text = None
        self._resume_prompt = None
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._plan_no_card_retry = False
        self._pending_compactions = []
        self._recompose_turn = False
        self._oneshot_enabled = False
        self._path_failure = None
        self._path_failure_card = None
        self._described_targets = {}
        self._restore_choice_cards = {}
        self._restore_differences = []
        self._cancel_event = threading.Event()
        self._intent_seq = 0
        self._open_plan = None
        self._open_question = None

    def select_session(self, session_id):
        if self.closed:
            return False
        if self.task is not None and self.task.state in ACTIVE_STATES and not self._restorable_pending:
            return False
        self._reset_runtime()
        session = None
        if isinstance(session_id, str) and session_id:
            try:
                session = self.store.load(session_id)
            except (OSError, ValueError):
                session = None
            if session is None:
                try:
                    session = Session(id=session_id)
                except ValueError:
                    session = Session()
        if session is None:
            session = Session()
        session.entries = self._dedupe_entries(session.entries)
        self.session = session
        self._skill_cards = {}
        self.work_mode = session.work_mode if session.work_mode in ("analysis", "authoring") else "analysis"
        self.builtin = None
        self.skills = []
        self.project_id = getattr(session, "project_id", "") or ""
        self.task = None
        self._restorable_pending = False
        if isinstance(session.task, dict):
            try:
                record = TaskRecord.from_dict(session.task)
            except (ValueError, TypeError):
                record = None
            if record is not None and record.state not in FINAL_STATES:
                if record.state in ACTIVE_STATES:
                    record.state = PAUSED
                    record.reason = record.reason or "上次任务未完成，等待确认继续或结束。"
                self.task = record
                self._restorable_pending = True
                self.work_mode = record.work_mode if record.work_mode in ("analysis", "authoring") else self.work_mode
                self.builtin = record.builtin if record.builtin in ("plan", "goal") else None
                if record.state == BLOCKED_CRITERION:
                    self.task.state = PAUSED
        self._restore_plugin_cards()
        for entry in session.entries:
            if isinstance(entry, dict):
                self._emit({"type": "entry", "entry": entry})
        self._emit_state()
        return True

    # ------------------------------------------------------------------ simple commands

    def set_work_mode(self, mode):
        if mode not in ("analysis", "authoring"):
            raise ValueError("Unknown work mode")
        if self.closed:
            return False
        if self.task is not None and self.task.state in ACTIVE_STATES and self.task.state != PAUSED:
            self._notice("任务运行中，请先暂停或结束当前任务再切换工作模式。", "work_mode_locked")
            return False
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择继续或结束任务。", "work_mode_locked")
            return False
        if mode == self.work_mode:
            return True
        self.work_mode = mode
        session = self._ensure_session()
        session.work_mode = mode
        if self._grant is not None:
            self._grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                                    plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
        self._save_session(emit=True)
        return True

    def set_builtin(self, name):
        if name not in (None, "plan", "goal"):
            raise ValueError("Unknown built-in Skill")
        if self.closed:
            return False
        if self.task is not None and self.task.state in ACTIVE_STATES and self.task.state != PAUSED:
            self._notice("任务运行中，请先暂停或结束任务再更改内置 Skill。", "builtin_locked")
            return False
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择继续或结束任务。", "builtin_locked")
            return False
        if name == self.builtin:
            return True
        self.builtin = name
        if self._grant is not None and (self.task is None or self.task.state in FINAL_STATES):
            self._grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                                    plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
        self._save_session(emit=True)
        return True

    def set_skills(self, ids):
        if self.closed:
            return False
        values = []
        if isinstance(ids, (list, tuple, set)):
            for item in ids:
                if isinstance(item, str) and item and item not in values:
                    values.append(item)
        elif isinstance(ids, str) and ids:
            values = [ids]
        self.skills = values
        self._emit_state()
        return True

    def set_effort(self, effort):
        if not isinstance(effort, str) or not effort.strip():
            return False
        self._effort = effort.strip()[:16]
        try:
            self.config.effort = self._effort
        except Exception:
            pass
        return True

    def set_project(self, project_id, *, validate=True):
        if self.closed:
            return False
        if project_id in (None, ""):
            self.project_id = ""
            if self.session is not None:
                self.session.project_id = ""
            self._save_session(emit=True)
            return True
        if not isinstance(project_id, str) or not _PLUGIN_ID.fullmatch(project_id):
            return False
        host = self._project_host_instance()
        if validate and host is not None and callable(getattr(host, "card_data", None)):
            try:
                data = host.card_data(project_id)
            except Exception:
                data = None
            if not isinstance(data, dict) or not data:
                self._notice("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
                return False
        self.project_id = project_id
        session = self._ensure_session()
        session.project_id = project_id
        self._save_session(emit=True)
        return True

    def recent_projects(self):
        host = self._project_host_instance()
        if host is None:
            return []
        fn = getattr(host, "recent", None)
        if not callable(fn):
            return []
        try:
            items = fn(limit=8)
        except TypeError:
            try:
                items = fn(8)
            except Exception:
                return []
        except Exception:
            return []
        if not isinstance(items, (list, tuple)):
            return []
        clean = []
        for item in items:
            if isinstance(item, dict):
                clean.append(_safe_json(item))
        return clean

    def open_projects_directory(self):
        """Open the plugin-projects directory in the file manager (user action, GUI thread)."""
        host = self._project_host_instance()
        opener = getattr(host, "open_directory", None) if host is not None else None
        if not callable(opener):
            return False
        try:
            opener()
        except Exception:
            return False
        return True

    def _invalidate_grant(self, reason):
        """Sources/directory/chat-only changed: old grant invalid, dependent work cancelled."""
        grant = self._grant
        if self._parked is not None:
            self._supersede_parked(reason)
        if self._open_question is not None:
            self._cancel_question_call(reason)
        if self._open_choice is not None:
            self._cancel_choice_call(reason)
        if grant is not None:
            try:
                self._grant.set_context(self.work_mode, self.builtin,
                                        oneshot=self._oneshot_enabled,
                                        plugin_actions=self._plugin_actions(),
                                        chat_only=bool(getattr(self.config, "chat_only", False)))
                self._grant.update(set(self.selected_sources), self._directory_path(),
                                   self.policy)
                self._grant.set_handlers(self._handlers())
            except (OSError, ValueError):
                pass
            self._memory = getattr(grant, "memory", None) if self._memory is not None else None
            if self._memory is not None:
                self._memory.clear()
                self._memory.uncertain = False
            self._described_targets.clear()
        self._notice("数据源或目录授权已变化，旧授权结果已失效。", "grant_changed")
        if self.task is not None and self.task.state in ACTIVE_STATES:
            if self._waiting_background:
                self._waiting_background = None
                self._pending_turn_prompt = ("数据源或目录授权已变化，之前的后台计算已取消；"
                                             "请基于当前已授权范围重新规划并继续。")
                self._pending_turn_reset_segment = False
                if self.task.state == WAITING_BACKGROUND:
                    self._transition(RUNNING, "授权已变化")
            if (self.task.state in (WAITING_ANSWER, WAITING_PLAN, WAITING_PERMISSION)
                    and self._parked is None and self._open_question is None
                    and self._open_plan is None and self._open_choice is None):
                if self._turn is not None:
                    self._close_turn("grant_changed")
                self._pending_turn_prompt = ("数据源或目录授权已变化，之前依赖旧授权的未执行步骤已作废；"
                                             "请基于当前已授权范围重新规划并继续。")
                self._pending_turn_reset_segment = False
                try:
                    self._transition(RUNNING, "授权已变化")
                except Exception:
                    pass
        self._save_session(emit=True)

    def toggle_source(self, source_id, on):
        if self.closed or not isinstance(source_id, str) or not source_id:
            return False
        before = set(self.selected_sources)
        if on:
            self.selected_sources.add(source_id)
        else:
            self.selected_sources.discard(source_id)
        if self.selected_sources == before:
            return True
        if self._grant is not None or (self.task is not None and self.task.state in ACTIVE_STATES):
            self._invalidate_grant("source_changed")
        else:
            self._emit_state()
        return True

    def set_directory(self, path):
        if self.closed:
            return False
        resolved = None
        if path:
            try:
                resolved = Path(str(path)).resolve(strict=True)
            except OSError:
                self._notice("导出目录不存在或无法访问。", "invalid_directory")
                return False
            if not resolved.is_dir():
                self._notice("请选择一个存在的导出目录。", "invalid_directory")
                return False
        if resolved == self._directory:
            return True
        self._directory = resolved
        try:
            self.config.set_directory(str(resolved) if resolved else None)
        except Exception:
            pass
        self._config_directory_seen = resolved
        if self._grant is not None or (self.task is not None and self.task.state in ACTIVE_STATES):
            self._invalidate_grant("directory_changed")
        else:
            self._emit_state()
        return True

    def _pause_task(self, reason, code="", notice=False):
        if self.task is None or self.task.state in FINAL_STATES or self.task.state == PAUSED:
            return
        self._paused_from = RUNNING
        self._transition(PAUSED, reason)
        if self._goal_card_id:
            self._update_goal_card()
        if notice:
            self._notice(reason, code)
        self._save_session(emit=True)

    def _sync_external_config(self):
        chat_only = bool(getattr(self.config, "chat_only", False))
        directory = self._directory_path()
        if self._config_chat_only_seen != chat_only:
            self._config_chat_only_seen = chat_only
            if self._grant is not None:
                if chat_only:
                    self._invalidate_grant("chat_only")
                    if self._grant is not None:
                        try:
                            self._grant.set_context(self.work_mode, self.builtin,
                                                    oneshot=self._oneshot_enabled,
                                                    plugin_actions=self._plugin_actions(),
                                                    chat_only=True)
                        except Exception:
                            pass
                    if self.task is not None and self.task.state in ACTIVE_STATES:
                        self._pause_task("已切换到仅问答模式，工作区授权已失效。",
                                         "chat_only", notice=True)
                else:
                    self._invalidate_grant("chat_only_off")
            self._emit_state()
        if directory != self._directory:
            self._directory = directory
            if self._grant is not None or (self.task is not None and self.task.state in ACTIVE_STATES):
                self._invalidate_grant("directory_changed")
        self._config_directory_seen = directory

    def close(self):
        if self.closed:
            return True
        self._sync_external_config()
        if self.task is not None and self.task.state not in FINAL_STATES:
            try:
                if self.task.state in ACTIVE_STATES:
                    transition(self.task, PAUSED, "窗口关闭，进度已保存")
            except ValueError:
                self.task.state = PAUSED
                self.task.reason = "窗口关闭，进度已保存"
            if self._turn is not None:
                self._close_turn("closed")
            for card_id, record in list(self._permission_cards.items()):
                if record.get("status") == "open":
                    record["status"] = "superseded"
                    record["note"] = "窗口关闭"
                    card = dict(record.get("card") or {}, status="superseded", note="窗口关闭")
                    record["card"] = card
                    self._emit_card(card)
            if self._open_question is not None:
                rec = self._open_question
                card = dict(rec.get("card") or {}, status="cancelled")
                rec["card"] = card
                self._emit_card(card)
                self._open_question = None
            if self._open_plan is not None:
                rec = self._open_plan
                card = dict(rec.get("card") or {}, status="superseded")
                rec["card"] = card
                self._emit_card(card)
                self._open_plan = None
                self._plan_record = None
            if self._open_choice is not None:
                rec = self._open_choice
                card = dict(rec.get("card") or {}, status="resolved")
                rec["card"] = card
                self._emit_card(card)
                self._open_choice = None
            if self._path_failure_card:
                rec = self._choice_cards.get(self._path_failure_card)
                if rec is not None and rec.get("status") == "open":
                    card = dict(rec.get("card") or {}, status="resolved")
                    rec["card"] = card
                    rec["status"] = "resolved"
                    self._emit_card(card)
                self._path_failure_card = None
                self._path_failure = None
            self._awaiting = None
            self._parked = None
        if self.task is not None and self.project_id:
            summary = self._project_summary()
            if isinstance(summary, dict) and summary.get("digest") and isinstance(self.task.usage, dict):
                self.task.usage["project_digest"] = summary.get("digest")
                self.task.usage["project_version"] = summary.get("version", "")
        # Save before revoking the grant so the unfinished task survives the restart.
        if self.task is not None or (self.session is not None and
                                     (self.session.entries or self.session.saved)):
            self._save_session(emit=False)
            self._save_session(emit=True)
        self._cancel_event.set()
        self._task_token += 1
        grant = self._grant
        self._grant = None
        if grant is not None:
            try:
                grant.revoke()
            except Exception:
                pass
        for session in list(self._mcp_sessions):
            try:
                session.revoke()
            except Exception:
                pass
        self._mcp_sessions.clear()
        host = self.project_host
        if host is not None and callable(getattr(host, "shutdown", None)):
            try:
                host.shutdown()
            except Exception:
                pass
        self._request = None
        self._turn = None
        self._held_calls.clear()
        self._parked = None
        self.closed = True
        return True

    def _transition(self, state, reason=""):
        task = self.task
        if task is None or state not in STATES:
            return
        if state == task.state:
            if reason:
                task.reason = str(reason)[:2000]
                task.updated = _now()
            return
        try:
            transition(task, state, reason)
        except ValueError:
            mid = None
            if RUNNING in TRANSITIONS.get(task.state, ()) and state in TRANSITIONS.get(RUNNING, ()):
                mid = RUNNING
            elif task.state != RUNNING and state in TRANSITIONS.get(RUNNING, ()):
                pass
            if mid is not None:
                transition(task, mid, reason)
                transition(task, state, reason)
            elif state in TRANSITIONS.get(RUNNING, ()):
                task.state = RUNNING
                task.updated = _now()
                transition(task, state, reason)
            else:
                task.state = state
                task.reason = str(reason)[:2000]
                task.updated = _now()

    # ------------------------------------------------------------------ policy and permissions

    def _op_digest(self, name, args):
        return fingerprint([name, args if isinstance(args, dict) else {}])

    def _permission_title(self, name, args):
        labels = {
            "export_1d": "导出曲线到所选目录", "export_map": "导出图像到所选目录",
            "observe_plot": "发送图像给模型", "preview": "发送预览图像给模型",
            "commit_result": "确认科研结果并正式登记", "manage_view": "删除页面",
            "operate_control": "操作界面工具栏或命令", "run_plugin_action": "运行已加载插件的动作",
            "run_oneshot_code": "运行一次性数值计算", "write_project_file": "修改插件工程文件",
            "delete_project_file": "删除插件工程文件", "test_project": "运行插件合成测试",
            "load_project": "首次热加载插件工程", "reload_project": "重新加载插件工程",
        }
        if name == "manage_view" and isinstance(args, dict) and args.get("action") != "delete_page":
            return "调整视图"
        if name == "preview" and not (isinstance(args, dict) and args.get("image")):
            return "核对临时结果"
        return labels.get(name, "执行 " + str(name))

    def _permission_target(self, name, args):
        args = args if isinstance(args, dict) else {}
        parts = []
        sid = args.get("source_id")
        if isinstance(sid, str) and sid:
            alias = ""
            manager = getattr(self.window, "source_manager", None)
            if manager is not None and callable(getattr(manager, "get", None)):
                try:
                    source = manager.get(sid)
                    alias = str(getattr(source, "alias", "") or "") if source is not None else ""
                except Exception:
                    alias = ""
            parts.append("数据源 " + (alias or sid[:8]))
        if args.get("page_id"):
            parts.append("页面 " + str(args["page_id"])[:12])
        if args.get("project_id"):
            parts.append("工程 " + str(args["project_id"]))
        if args.get("filename"):
            parts.append("文件 " + str(args["filename"]))
        if args.get("result_id"):
            parts.append("临时结果 " + str(args["result_id"])[:12])
        if args.get("action_id"):
            parts.append("动作 " + str(args["action_id"]))
        if not parts and args.get("control_id"):
            parts.append("控件 " + str(args["control_id"])[:24])
        return " · ".join(parts) if parts else "当前窗口"

    def _permission_impact(self, name, args):
        args = args if isinstance(args, dict) else {}
        if name in ("export_1d", "export_map"):
            filename = args.get("filename") or "结果文件"
            directory = self._directory_path()
            return "将在导出目录新建 " + str(filename) + ("（" + str(directory) + "）" if directory else "") + "，不覆盖已有文件"
        if name in ("observe_plot",) or (name == "preview" and args.get("image")):
            return "仅随这一次模型请求发送图像，发送后无法撤回"
        if name == "commit_result":
            return "将登记为正式结果页并保留判据与实测范围"
        if name == "manage_view" and args.get("action") == "delete_page":
            return "将删除该页面并关闭对应视图，操作不可撤销"
        if name == "operate_control":
            return "将操作当前页面的工具栏、菜单或命令"
        if name == "run_plugin_action":
            return "将调用已加载插件公开的动作并可能修改结果或页面"
        if name == "run_oneshot_code":
            return "将在受限进程中按授权只读输入执行数值计算，不创建插件工程或 Skill"
        if name in ("write_project_file", "delete_project_file"):
            path = args.get("path") or "工程文件"
            return "将修改当前绑定插件工程的 " + str(path) + "（保留可恢复的上一个修订）"
        if name in ("load_project", "reload_project"):
            return "将在当前 BandScope 窗口内加载插件代码，不会安装或导出"
        if name == "test_project":
            return "将在受限进程用合成数据运行测试，不读取实验数据"
        if name == "preview":
            return "只核对临时结果，不登记结果页"
        return "按当前授权执行该操作"

    def _permission_preview(self, name, args):
        args = args if isinstance(args, dict) else {}
        preview = {"kind": "tool", "name": name}
        if args.get("filename"):
            preview["filename"] = str(args["filename"])[:128]
        if args.get("criterion"):
            preview["criterion"] = str(args["criterion"])[:200]
        if name == "commit_result":
            preview["artifact"] = str(args.get("artifact") or "")
            preview["result_id"] = str(args.get("result_id") or "")
        if name == "observe_plot" or (name == "preview" and args.get("image")):
            preview["image"] = True
        if name == "run_oneshot_code":
            preview["inputs"] = [str(item.get("name") or "") for item in (args.get("inputs") or [])
                                 if isinstance(item, dict)][:8]
            preview["outputs"] = [str(item.get("name") or "") for item in (args.get("outputs") or [])
                                  if isinstance(item, dict)][:8]
        if name == "manage_view" and args.get("action") == "delete_page":
            preview["page_id"] = str(args.get("page_id") or "")
        return preview

    def _permission_card_payload(self, card_id, name, args, status="open", note="", forced=False):
        return {
            "kind": "permission", "id": card_id, "status": status,
            "title": self._permission_title(name, args),
            "target": self._permission_target(name, args),
            "impact": self._permission_impact(name, args),
            "preview": self._permission_preview(name, args),
            "details": _safe_json(args if isinstance(args, dict) else {}),
            "forced": bool(forced), "note": note,
        }

    def set_policy(self, level):
        if level not in policy.LEVELS:
            raise ValueError("Unknown permission level")
        if self.closed:
            return False
        before = self.policy
        if level == before:
            return True
        self.policy = level
        affected = []
        record_change = None
        grant = self._grant
        if grant is not None:
            record_change = grant.set_policy(level)
        if record_change is None:
            record_change = {"kind": "level", "time": _now(), "before": before, "after": level,
                             "epoch": 0, "affected": [], "outcome": "changed"}
            log = getattr(self, "_policy_log", None)
            if log is None:
                self._policy_log = []
            self._policy_log.append(record_change)
        continued_any = False
        for card_id, rec in list(self._permission_cards.items()):
            if rec.get("status") != "open":
                continue
            op_class = rec.get("op_class") or "sensitive"
            if rec.get("forced") or policy.forced(op_class):
                affected.append({"card_id": card_id, "operation": rec.get("name"),
                                 "outcome": "waiting"})
                continue
            decision = policy.decide(level, op_class)
            if decision == "auto":
                rec["status"] = "auto"
                rec["note"] = "按新授权继续"
                rec["resolved_at"] = _now()
                card = dict(rec["card"], status="auto", note="按新授权继续")
                rec["card"] = card
                continued_any = True
                affected.append({"card_id": card_id, "operation": rec.get("name"),
                                 "outcome": "continued"})
                self._emit_card(card)
                self._record_approval(rec.get("name", ""), True, op_class=op_class,
                                      policy_level=level, details={"auto": True, "card_id": card_id})
                self._notice("按新授权继续：" + self._permission_title(rec.get("name", ""), rec.get("args", {})),
                             "policy_continued")
            else:
                affected.append({"card_id": card_id, "operation": rec.get("name"),
                                 "outcome": "waiting"})
        record_change["affected"] = affected
        record_change["outcome"] = ("continued" if continued_any else
                                    ("waiting" if affected else "changed"))
        self._emit_state()
        return True

    def approve(self, card_id):
        rec = self._permission_cards.get(str(card_id))
        if not rec or rec.get("status") != "open":
            return False
        rec["status"] = "approved"
        rec["resolved_at"] = _now()
        card = dict(rec["card"], status="approved", note="")
        rec["card"] = card
        self._emit_card(card)
        self._record_approval(rec.get("name", ""), True, op_class=rec.get("op_class", ""),
                              policy_level=self.policy, details={"card_id": rec.get("card_id")})
        self._leave_wait()
        self._emit_state()
        return True

    def decline(self, card_id):
        rec = self._permission_cards.get(str(card_id))
        if not rec or rec.get("status") != "open":
            return False
        rec["status"] = "declined"
        rec["resolved_at"] = _now()
        card = dict(rec["card"], status="declined", note="")
        rec["card"] = card
        self._emit_card(card)
        self._record_approval(rec.get("name", ""), False, op_class=rec.get("op_class", ""),
                              policy_level=self.policy, details={"card_id": rec.get("card_id")})
        self._leave_wait()
        self._emit_state()
        return True

    def _mark_permission(self, card_id, status, note=""):
        rec = self._permission_cards.get(str(card_id))
        if not rec or rec.get("status") != "open":
            return False
        rec["status"] = status
        rec["note"] = note
        rec["resolved_at"] = _now()
        card = dict(rec["card"], status=status, note=note)
        rec["card"] = card
        self._emit_card(card)
        approved = status in ("approved", "auto")
        self._record_approval(rec.get("name", ""), approved, op_class=rec.get("op_class", ""),
                              policy_level=self.policy,
                              details={"card_id": rec.get("card_id"), "superseded": status == "superseded"} if status == "superseded" else {"card_id": rec.get("card_id")})
        return True

    def _supersede_parked(self, reason):
        parked = self._parked
        if not parked:
            return
        card_id = parked.get("permission_id")
        rec = self._permission_cards.get(card_id)
        if rec is not None:
            current = rec.get("status")
            if current == "open":
                self._mark_permission(card_id, "superseded", str(reason or "")[:60])
            elif current == "auto":
                # Released by a level change but not yet executed: a later revoke still blocks it.
                rec["status"] = "superseded"
                rec["note"] = str(reason or "superseded")[:60]
                card = dict(rec["card"], status="superseded", note=rec["note"])
                rec["card"] = card
                self._emit_card(card)
        parked["status"] = "superseded"
        parked["reason"] = str(reason or "superseded")

    # ------------------------------------------------------------------ task commands

    def _snapshot_skills(self):
        items = []
        store = self._skill_store_instance()
        for sid in list(self.skills):
            if not isinstance(sid, str) or not sid:
                continue
            skill = None
            try:
                skill = store.get(sid) if store is not None else None
            except Exception:
                skill = None
            if skill is not None:
                items.append({"id": skill.id, "name": skill.name, "summary": skill.summary,
                              "body": skill.body})
            else:
                items.append({"id": sid, "name": sid, "summary": "", "body": ""})
        return items

    def _make_user_entry(self, text, skills=(), builtin=None):
        stamp = _now()
        entry = {"kind": "user", "text": str(text), "id": _message_id(text, stamp),
                 "time": stamp, "turn": self._turn_index}
        names = [str(item.get("name") or item.get("id") or "") for item in (skills or [])
                 if isinstance(item, dict) and (item.get("name") or item.get("id"))]
        if names:
            entry["skills"] = names
        if builtin in ("plan", "goal"):
            entry["builtin"] = builtin
        return entry

    def _add_task_skills(self, snapshot):
        if self.task is None or not snapshot:
            return
        existing = {str(item.get("id") or "") for item in self.task.skills if isinstance(item, dict)}
        for item in snapshot:
            if str(item.get("id") or "") not in existing:
                self.task.skills.append(item)
                existing.add(str(item.get("id") or ""))

    def _explicit_path_request(self, text):
        """Conservative matcher for a user message that already names the path explicitly."""
        value = str(text or "").strip()
        if not value or len(value) > 2000:
            return None
        if re.match(r"^(?:怎么|如何|怎样|能不能|可以吗)|^(?:what|how)\b", value, re.I):
            return None
        if re.search(r"(?:不要|别|不用|无需)\s*(?:切换?到|进入|用|写)?\s*(?:插件制作|一次性|临时)", value):
            return None
        if _EXPLICIT_AUTHORING.search(value):
            return "authoring"
        if _EXPLICIT_ONESHOT.search(value):
            return "oneshot"
        return None

    def _progress_answer(self):
        task = self.task
        if task is None:
            return "当前没有正在进行的任务。"
        criteria = self._criteria()
        passed = sum(1 for item in criteria if item.state == PASSED)
        total = len(criteria)
        parts = ["当前状态：" + STATE_LABELS.get(task.state, str(task.state))]
        if task.goal:
            parts.append("目标：" + str(task.goal)[:80])
        if total:
            parts.append(f"验收条件已通过 {passed}/{total}")
        if task.steps:
            last = task.steps[-1]
            text = last.get("text") if isinstance(last, dict) else str(last)
            if text:
                parts.append("当前步骤：" + str(text)[:80])
        if isinstance(task.usage, dict) and task.usage.get("requests"):
            parts.append(f"已请求模型 {task.usage.get('requests')} 次")
        if task.segments:
            parts.append(f"已执行 {task.segments} 段")
        return "；".join(parts) + "。"

    def _supplement_question(self, card_id, text):
        rec = self._open_question
        if not rec or rec.get("card_id") != card_id:
            return False
        questions = rec.get("questions") or []
        if len(questions) == 1 and questions[0].get("allow_text"):
            qid = str(questions[0].get("id"))
            result = self.answer(card_id, {qid: {"selected": [], "text": text}})
            return bool(result and isinstance(result, dict) and result.get("ok", True) is not False)
        self._question_supplement[card_id] = text
        self._notice("已将输入作为问题卡的补充回答；请选择选项后提交。", "answer_supplement")
        return True

    def send(self, text):
        if not isinstance(text, str):
            return False
        prompt = text.strip()
        if not prompt:
            return False
        if self.closed:
            return False
        self._sync_external_config()
        session = self._ensure_session()
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择「继续」或「结束任务」。", "restore_pending")
            return False
        task = self.task
        if task is not None and task.state not in FINAL_STATES:
            compact = prompt.replace(" ", "").replace("　", "")
            if _PROGRESS_ONLY.match(compact) or _PROGRESS_ONLY.match(prompt):
                self._record_entry({"kind": "assistant", "text": self._progress_answer()})
                return True
            if self._open_question is not None:
                if self._supplement_question(self._open_question["card_id"], prompt):
                    return True
            if self._open_choice is not None and self._open_choice.get("kind") == "path_choice":
                rec = self._open_choice
                options = {str(opt.get("id")): opt for opt in rec.get("card", {}).get("options", [])
                           if isinstance(opt, dict)}
                if rec.get("card", {}).get("allow_text", True) and "manual_input" in options:
                    return bool(self.choice_action(rec["card_id"],
                                                   {"option": "manual_input", "text": prompt}))
            if len(self._queued_appends) >= MAX_APPENDS:
                self._notice("待处理的补充指令过多，请等待采纳或先停止任务。", "append_limit")
                return False
            snapshot = self._snapshot_skills()
            self._add_task_skills(snapshot)
            entry = self._make_user_entry(prompt, snapshot)
            entry["pending"] = True
            self._queued_appends.append({"text": prompt, "entry": entry})
            self._record_entry(entry)
            if snapshot and self.skills:
                self.skills = []
                self._emit_state()
            return True
        # New task.
        self._current_settings()
        limit = getattr(self.config, "session_tokens", 0)
        if isinstance(limit, int) and limit > 0 and int(session.tokens or 0) >= limit:
            self._notice("已达到本会话 token 用量上限，请提高上限或新建会话。", "budget_exceeded")
            self._notify_state()
            return {"ok": False, "error": "budget_exceeded"}
        work_mode = self.work_mode if self.work_mode in ("analysis", "authoring") else "analysis"
        builtin = self.builtin if self.builtin in ("plan", "goal") else None
        explicit = self._explicit_path_request(prompt) if builtin != "plan" else None
        oneoff_hint = explicit == "oneshot"
        if explicit == "authoring":
            work_mode = "authoring"
            self.work_mode = "authoring"
        snapshot = self._snapshot_skills()
        self._reset_runtime()
        self._ensure_session()
        if self.session.title in ("", "新对话"):
            self.session.title = auto_title(prompt)
        if explicit == "authoring":
            self.session.work_mode = "authoring"
            self._notice("已按你的明确要求进入插件制作。", "path_authoring")
        if oneoff_hint:
            self._oneshot_enabled = True
        self.task = TaskRecord(id=uuid.uuid4().hex, session_id=self.session.id,
                               work_mode=work_mode, builtin=builtin, skills=snapshot, goal=prompt,
                               state=PREPARING, created=_now(), updated=_now())
        self.task.usage = {"requests": 0, "corrections": 0, "scope_version": 1,
                           "token_base": int(self.session.tokens or 0)}
        if explicit == "authoring":
            self.task.decisions.append("用户明确要求：切到插件制作")
        elif oneoff_hint:
            self.task.usage["oneshot"] = 1
            self.task.decisions.append("用户明确要求：写一次性代码验证并返回结果")
            self._notice("已按你的明确要求选择一次性计算路径：不创建插件工程或 Skill。", "path_oneshot")
        self._transition(RUNNING, "开始任务")
        self._memory = TaskMemory()
        self._grant = self._new_grant(goal=prompt)
        entry = self._make_user_entry(prompt, snapshot, builtin=builtin)
        self._record_entry(entry, save=False)
        self.skills = []
        self._pending_turn_prompt = prompt
        self._pending_turn_reset_segment = True
        if self.task.builtin == "goal":
            self._ensure_goal_card(create=True)
        self._save_session(emit=True)
        return True

    def _notify_state(self):
        self._emit_state()

    def _current_settings(self):
        value = getattr(self.config, "settings", None)
        if callable(value):
            return value()
        if value is not None and hasattr(value, "url"):
            return value
        raise Rejected("no_provider")

    def _supports_plot(self):
        try:
            settings = self._current_settings()
            return bool(settings is not None and settings.supports_plot())
        except Exception:
            return False

    def _new_grant(self, goal=""):
        token = self._task_token
        if self._memory is None:
            self._memory = TaskMemory()
        grant = AgentSession(
            self.window, set(self.selected_sources), self._directory_path(), mode=self.policy,
            confirm=self._confirm_callback,
            approve_image=self._approve_image_callback if self._supports_plot() else None,
            show_preview=self._show_preview_callback, goal=goal or (self.task.goal if self.task else ""),
            memory=self._memory)
        grant.cancelled = lambda: self.closed or self._cancel_event.is_set() or self._task_token != token
        work_mode = self.task.work_mode if self.task is not None else self.work_mode
        builtin = self.task.builtin if self.task is not None else self.builtin
        grant.set_context(work_mode, builtin, oneshot=self._oneshot_enabled,
                          plugin_actions=self._plugin_actions(),
                          chat_only=bool(getattr(self.config, "chat_only", False)))
        grant.set_handlers(self._handlers())
        return grant

    def pause(self):
        if self.closed:
            return False
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择继续或结束任务。", "restore_pending")
            return False
        task = self.task
        if task is None or task.state in FINAL_STATES:
            return False
        if task.state == PAUSED:
            return True
        old = task.state
        self._paused_from = old if old in (RUNNING, WAITING_ANSWER, WAITING_PERMISSION,
                                           WAITING_PLAN, WAITING_BACKGROUND) else RUNNING
        self._paused_at = (self._mono(), self._mono_real())
        if self._wait_started is not None:
            self._leave_wait()
        if self._background_wait_since is not None:
            elapsed_clock = max(0.0, self._mono() - self._background_wait_since[0])
            elapsed_mono = max(0.0, self._mono_real() - self._background_wait_since[1])
            if self._segment_started_clock is not None:
                self._segment_started_clock += elapsed_clock
            if self._turn is not None and elapsed_mono:
                try:
                    self._turn.shift(elapsed_mono)
                except Rejected:
                    pass
            self._background_wait_since = None
        self._transition(PAUSED, "用户暂停")
        if self._goal_card_id:
            self._update_goal_card()
        self._notice("任务已暂停；正在进行的操作会在安全点收尾，已确认的结果会保留。", "paused")
        self._save_session(emit=True)
        return True

    def resume(self):
        if self.closed:
            return False
        if self._restorable_pending:
            return self.restore_continue()
        task = self.task
        if task is None or task.state != PAUSED:
            return False
        self._sync_external_config()
        elapsed_clock, elapsed_mono = 0.0, 0.0
        if self._paused_at is not None:
            elapsed_clock = max(0.0, self._mono() - self._paused_at[0])
            elapsed_mono = max(0.0, self._mono_real() - self._paused_at[1])
            self._paused_at = None
        if self._segment_started_clock is not None:
            self._segment_started_clock += elapsed_clock
        if self._turn is not None and elapsed_mono:
            try:
                self._turn.shift(elapsed_mono)
            except Rejected:
                pass
        # A paused task returns to its own mode, built-in Skill and goal.
        self.work_mode = task.work_mode if task.work_mode in ("analysis", "authoring") else "analysis"
        self.builtin = task.builtin if task.builtin in ("plan", "goal") else None
        if self.session is not None:
            self.session.work_mode = self.work_mode
        if self._grant is None:
            self._grant = self._new_grant(goal=task.goal)
        else:
            # Re-check scope; a changed source/directory invalidates the old grant.
            directory = self._directory_path()
            chat_only = bool(getattr(self.config, "chat_only", False))
            grant = self._grant
            try:
                changed = (frozenset(self.selected_sources) != grant.sources
                           or directory != grant.directory
                           or bool(grant.chat_only) != chat_only)
            except Exception:
                changed = True
            if changed:
                try:
                    grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                                      plugin_actions=self._plugin_actions(), chat_only=chat_only)
                    grant.update(set(self.selected_sources), directory, self.policy)
                    grant.set_handlers(self._handlers())
                except (OSError, ValueError):
                    pass
                if self._memory is not None:
                    self._memory = getattr(grant, "memory", self._memory)
                    self._memory.clear()
            grant.set_policy(self.policy)
            grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                              plugin_actions=self._plugin_actions(), chat_only=chat_only)
            grant.set_handlers(self._handlers())
        recovered, unresolved = self._recover_intents()
        if unresolved:
            self._notice("有写入结果仍待核对，任务保持暂停：" + "；".join(unresolved)[:300],
                         "write_unknown")
            self._emit_state()
            return False
        target = self._paused_from or RUNNING
        self._paused_from = None
        text = self._pending_reply_text
        self._pending_reply_text = None
        if text is not None:
            try:
                self._transition(RUNNING, "继续任务")
            except Exception:
                pass
            self._after_text_reply(text, already_recorded=True)
            self._save_session(emit=True)
            return True
        if target in (WAITING_ANSWER, WAITING_PLAN, WAITING_PERMISSION) and (
                (self._open_question and target == WAITING_ANSWER)
                or (self._open_plan and target == WAITING_PLAN)
                or (self._parked and target == WAITING_PERMISSION)):
            self._transition(target, "继续等待用户")
            self._enter_wait()
        elif target == WAITING_BACKGROUND and self._waiting_background:
            self._transition(WAITING_BACKGROUND, "继续等待后台计算")
            if self._background_wait_since is None:
                self._background_wait_since = (self._mono(), self._mono_real())
        else:
            self._transition(RUNNING, "继续任务")
            if self._held_calls:
                self._held_prepared = False
            elif self._turn is None and self._pending_turn_prompt is None:
                prompt = self._resume_prompt or "请从断点继续未完成的任务，不要重复已完成的步骤。"
                self._resume_prompt = None
                self._pending_turn_prompt = prompt
                self._pending_turn_reset_segment = False
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        return True

    def stop(self):
        if self.closed:
            return False
        if self._restorable_pending:
            return self.restore_end()
        task = self.task
        if task is None or task.state in FINAL_STATES:
            self._queued_appends = []
            return False
        self._task_token += 1
        self._cancel_event.set()
        self._close_turn("stopped")
        # Resolve every open card as cancelled/superseded; pending approvals never revive.
        if self._parked:
            self._supersede_parked("stopped")
            self._parked = None
        if self._open_question:
            rec = self._open_question
            card = dict(rec.get("card", {}), status="cancelled")
            self._emit_card(card)
            self._record_approval("ask_user", False, details={"cancelled": True})
            self._open_question = None
            self._awaiting = None
        if self._open_plan:
            rec = self._open_plan
            card = dict(rec.get("card", {}), status="superseded")
            self._emit_card(card)
            self._open_plan = None
            self._awaiting = None
        if self._open_choice:
            rec = self._open_choice
            card = dict(rec.get("card", {}), status="resolved")
            self._emit_card(card)
            self._open_choice = None
            self._awaiting = None
        if self._path_failure_card:
            rec = self._choice_cards.get(self._path_failure_card)
            if rec is not None:
                card = dict(rec.get("card", {}), status="resolved")
                self._emit_card(card)
            self._path_failure_card = None
            self._path_failure = None
        for card_id, rec in list(self._permission_cards.items()):
            if rec.get("status") == "open":
                card = dict(rec["card"], status="superseded", note="已停止")
                rec["status"] = "superseded"
                rec["rec_note"] = "已停止"
                rec["card"] = card
                self._emit_card(card)
                self._record_approval(rec.get("name", ""), False, op_class=rec.get("op_class", ""),
                                      policy_level=self.policy,
                                      details={"card_id": card_id, "superseded": True})
        self._held_calls.clear()
        self._queued_appends = []
        self._waiting_background = None
        self._wait_started = None
        self._background_wait_since = None
        self._pending_turn_prompt = None
        self._resume_prompt = None
        self._pending_reply_text = None
        if self.task is not None and isinstance(self.task.background, dict):
            for task_id, info in list(self.task.background.items()):
                if isinstance(info, dict) and str(info.get("state") or "").lower() in (
                        "running", "pending", "queued", "background", "submitted", "started"):
                    info["state"] = "cancelled"
                    self.task.background[task_id] = info
        self._cancel_background()
        self._transition(STOPPED, "用户停止")
        self.task.pending = [item for item in self.task.pending
                             if not (isinstance(item, dict) and item.get("kind") == "intent")]
        if self._goal_card_id:
            self._update_goal_card()
        kept = self._artifact_labels()
        note = "已停止任务。已发出的模型请求可能计费，已完成的写入不会撤销。"
        if kept:
            note += "已保留产物：" + "、".join(kept[:8]) + "。"
        self._release_grant(end_turn=True)
        self._memory = None
        self.builtin = None
        if self._open_plan is None and self.session is not None:
            self.session.work_mode = self.work_mode
        self._notice(note, "stopped")
        self._save_session(emit=True)
        return True

    def _cancel_background(self):
        for session in [self._grant] + list(self._mcp_sessions):
            if session is not None:
                try:
                    session.tasks.cancel_all()
                except Exception:
                    pass

    # ------------------------------------------------------------------ cards and actions

    def _criteria(self):
        if self.task is None:
            return []
        return [item for item in self.task.criteria if isinstance(item, Criterion)]

    def _enter_wait(self):
        if self._wait_started is None:
            self._wait_started = (self._mono(), self._mono_real())

    def _leave_wait(self):
        if self._wait_started is None:
            return
        clock_start, mono_start = self._wait_started
        self._wait_started = None
        elapsed_clock = max(0.0, self._mono() - clock_start)
        elapsed_mono = max(0.0, self._mono_real() - mono_start)
        if self._segment_started_clock is not None:
            self._segment_started_clock += elapsed_clock
        if self._turn is not None and elapsed_mono:
            try:
                self._turn.shift(elapsed_mono)
            except Rejected:
                pass

    def _settle_turn_call(self, turn, call, receipt):
        if turn is None or not isinstance(call, dict):
            return False
        try:
            turn.settle(call.get("call_id"), call.get("name"), call.get("args"), receipt,
                        session=self._grant)
            return True
        except (Rejected, ValueError):
            return False

    def answer(self, card_id, answers):
        if self.closed:
            return False
        rec = self._open_question
        if not rec or str(rec.get("card_id")) != str(card_id):
            self._notice("该问题卡已过期或已处理。", "card_stale")
            return {"ok": False, "error": "card_stale"}
        questions = [q for q in (rec.get("questions") or []) if isinstance(q, dict)]
        if not isinstance(answers, dict):
            self._notice("回答格式不正确。", "invalid_answer")
            return {"ok": False, "error": "invalid_answer"}
        supplement = self._question_supplement.get(str(card_id))
        normalized = {}
        for question in questions:
            qid = str(question.get("id"))
            raw = answers.get(qid)
            selected = []
            text = ""
            if isinstance(raw, dict):
                sel = raw.get("selected")
                if sel is None:
                    sel = raw.get("options") if raw.get("options") is not None else raw.get("choice")
                if isinstance(sel, str):
                    sel = [sel] if sel else []
                if isinstance(sel, (list, tuple)):
                    for item in sel:
                        if isinstance(item, str) and item not in selected:
                            selected.append(item)
                if raw.get("text") is not None:
                    text = str(raw.get("text") or "").strip()
            elif isinstance(raw, (list, tuple)):
                selected = [str(item) for item in raw if isinstance(item, str)]
            elif isinstance(raw, str):
                text = raw.strip()
            if supplement and question.get("allow_text") and not text:
                text = str(supplement).strip()
            options = [item for item in (question.get("options") or []) if isinstance(item, dict)]
            option_ids = {str(item.get("id")) for item in options}
            if any(item not in option_ids for item in selected):
                self._notice("回答包含未知选项，请重新选择。", "invalid_answer")
                return {"ok": False, "error": "invalid_answer", "question_id": qid}
            if str(question.get("selection") or "single") == "single" and len(selected) > 1:
                self._notice("单选题只能选择一个选项。", "invalid_answer")
                return {"ok": False, "error": "invalid_answer", "question_id": qid}
            if not selected and not text:
                self._notice("请回答所有问题：选择选项或填写文字。", "invalid_answer")
                return {"ok": False, "error": "invalid_answer", "question_id": qid}
            if text and not selected and not question.get("allow_text"):
                self._notice("该题不允许自由填写，请选择一个选项。", "invalid_answer")
                return {"ok": False, "error": "invalid_answer", "question_id": qid}
            labels = [str(item.get("label") or item.get("id")) for item in options
                      if str(item.get("id")) in selected]
            normalized[qid] = {"id": qid, "question_id": qid, "selected": selected,
                               "labels": labels, "text": text}
        card = dict(rec["card"], status="answered", answers=normalized)
        self._emit_card(card)
        self._question_supplement.pop(str(card_id), None)
        receipt = {
            "ok": True,
            "question_ids": [str(q.get("id")) for q in questions],
            "answers": normalized,
            "summary": "已收到用户回答：" + "；".join(
                (normalized[str(q.get("id"))]["text"]
                 or "、".join(normalized[str(q.get("id"))]["labels"])
                 or "已选择") for q in questions if str(q.get("id")) in normalized)[:300],
        }
        call = rec.get("call") or {}
        turn = rec.get("turn")
        self._open_question = None
        self._awaiting = None
        self._leave_wait()
        self._settle_turn_call(turn, call, receipt)
        self._record_tool("ask_user", call.get("args", {}), receipt,
                          call_id=call.get("call_id", ""), summary="已收到回答")
        if self.task is not None:
            if self.task.state == WAITING_ANSWER:
                self._transition(RUNNING, "已收到用户回答")
            elif self.task.state == PAUSED:
                self._paused_from = RUNNING
        self._save_session(emit=True)
        return {"ok": True, "answers": normalized, "question_ids": receipt["question_ids"]}

    def _cancel_question_call(self, reason):
        rec = self._open_question
        if not rec:
            return
        card = dict(rec["card"], status="cancelled")
        self._emit_card(card)
        call = rec.get("call") or {}
        self._settle_turn_call(rec.get("turn"), call,
                               failure("not_executed", reason=str(reason or "cancelled"),
                                       executed=False))
        self._record_tool("ask_user", call.get("args", {}),
                          failure("not_executed", reason=str(reason or "cancelled"), executed=False),
                          call_id=call.get("call_id", ""), summary="未执行")
        self._open_question = None
        self._awaiting = None
        self._leave_wait()

    def _cancel_plan_call(self, reason):
        rec = self._open_plan
        if not rec:
            return
        card = dict(rec.get("card", {}), status="superseded")
        self._emit_card(card)
        call = rec.get("call") or {}
        self._settle_turn_call(rec.get("turn"), call,
                               failure("not_executed", reason=str(reason or "cancelled"),
                                       executed=False))
        self._record_tool("present_plan", call.get("args", {}),
                          failure("not_executed", reason=str(reason or "cancelled"), executed=False),
                          call_id=call.get("call_id", ""), summary="未执行")
        self._open_plan = None
        self._awaiting = None
        self._plan_record = None
        self._leave_wait()

    def _cancel_choice_call(self, reason):
        rec = self._open_choice
        if not rec:
            return
        card = dict(rec.get("card", {}), status="resolved")
        self._emit_card(card)
        call = rec.get("call")
        if call:
            failed = failure("not_executed", reason=str(reason or "cancelled"), executed=False)
            self._settle_turn_call(rec.get("turn"), call, failed)
            self._record_tool(call.get("name") or "ask_user", call.get("args", {}), failed,
                              call_id=call.get("call_id", ""), summary="未执行")
        self._open_choice = None
        self._awaiting = None
        self._leave_wait()

    def cancel_card(self, card_id):
        if self.closed:
            return False
        cid = str(card_id)
        if self._permission_cards.get(cid):
            return self.decline(cid)
        if self._open_question and str(self._open_question.get("card_id")) == cid:
            rec = self._open_question
            card = dict(rec["card"], status="cancelled")
            self._emit_card(card)
            call = rec.get("call") or {}
            self._settle_turn_call(rec.get("turn"), call,
                                   failure("cancelled", executed=False, requires_user=True))
            self._record_tool("ask_user", call.get("args", {}),
                              failure("cancelled", executed=False, requires_user=True),
                              call_id=call.get("call_id", ""), summary="已取消")
            self._open_question = None
            self._awaiting = None
            self._leave_wait()
            self._close_turn("cancelled")
            self._paused_from = RUNNING
            self._resume_prompt = "用户取消了上一次询问。请根据已确认条件继续，或重新提出必要的问题。"
            if self.task is not None and self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "用户取消了询问")
            self._notice("已取消本次询问，任务已暂停。", "question_cancelled")
            self._save_session(emit=True)
            return True
        if self._open_plan and str(self._open_plan.get("card_id")) == cid:
            return self.plan_action(cid, self._open_plan.get("version"), "exit")
        if self._skill_cards.get(cid):
            return bool(self.skill_action(cid, "cancel") is not False)
        if self._open_choice and str(self._open_choice.get("card_id")) == cid:
            rec = self._open_choice
            card = dict(rec["card"], status="resolved")
            self._emit_card(card)
            call = rec.get("call")
            if call:
                failed = failure("cancelled", executed=False, requires_user=True)
                self._settle_turn_call(rec.get("turn"), call, failed)
                self._record_tool(call.get("name") or "ask_user", call.get("args", {}), failed,
                                  call_id=call.get("call_id", ""), summary="已取消")
            self._open_choice = None
            self._awaiting = None
            self._leave_wait()
            self._close_turn("cancelled")
            self._paused_from = RUNNING
            self._resume_prompt = "用户取消了选择。请根据当前授权与已知条件继续，或重新询问。"
            if self.task is not None and self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "用户取消了选择")
            self._notice("已取消本次选择，任务已暂停。", "choice_cancelled")
            self._save_session(emit=True)
            return True
        if self._path_failure_card and str(self._path_failure_card) == cid:
            rec = self._choice_cards.get(cid)
            if rec and rec.get("status") == "open":
                card = dict(rec["card"], status="resolved")
                rec["card"] = card
                self._emit_card(card)
            self._path_failure = None
            self._path_failure_card = None
            self._leave_wait()
            self._paused_from = RUNNING
            self._resume_prompt = "用户取消了路径选择。请总结当前进度并等待进一步指示，不要擅自换路或重试。"
            if self.task is not None and self.task.state not in FINAL_STATES:
                try:
                    self._transition(PAUSED, "用户取消了路径选择")
                except Exception:
                    pass
            self._notice("已取消路径选择，任务已暂停。", "choice_cancelled")
            self._save_session(emit=True)
            return True
        if self._restore_choice_cards.get(cid):
            rec = self._restore_choice_cards.get(cid)
            card = dict(rec["card"], status="resolved")
            rec["card"] = card
            self._emit_card(card)
            self._notice("已收起差异提示；请重新选择继续、重新绑定或结束任务。", "restore_choice_closed")
            self._save_session(emit=True)
            return True
        return False

    def _normalize_choice(self, choice):
        option = None
        text = ""
        if isinstance(choice, dict):
            raw = choice.get("option")
            if raw is None:
                raw = choice.get("id")
            if isinstance(raw, (list, tuple)):
                raw = raw[0] if raw else None
            if isinstance(raw, str) and raw.strip():
                option = raw.strip()
            text = str(choice.get("text") or "").strip()
        elif isinstance(choice, str) and choice.strip():
            option = choice.strip()
        return option, text

    def _switch_to_authoring(self, prompt_prefix=""):
        task = self.task
        if task is not None:
            task.work_mode = "authoring"
            task.decisions.append("用户选择：切到插件制作")
        self.work_mode = "authoring"
        if self.session is not None:
            self.session.work_mode = "authoring"
        if self._grant is not None:
            self._grant.set_context("authoring", task.builtin if task else self.builtin,
                                    oneshot=False, plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
            self._grant.set_handlers(self._handlers())
        self._emit_state()

    def _enable_oneshot(self):
        self._oneshot_enabled = True
        if self.task is not None:
            self.task.usage["oneshot"] = 1
            self.task.decisions.append("用户选择：写一次性代码验证并返回结果")
        if self._grant is not None:
            self._grant.set_context(self.work_mode, self.task.builtin if self.task else self.builtin,
                                    oneshot=True, plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
            self._grant.set_handlers(self._handlers())

    def _bump_scope(self):
        task = self.task
        if task is None:
            return
        if not isinstance(task.usage, dict):
            task.usage = {}
        task.usage["scope_version"] = int(task.usage.get("scope_version", 1) or 1) + 1
        for criterion in self._criteria():
            criterion.state = PENDING
            criterion.evidence = ""

    def choice_action(self, card_id, choice):
        if self.closed:
            return False
        cid = str(card_id)
        option, text = self._normalize_choice(choice)
        # Restore-difference card.
        rec = self._restore_choice_cards.get(cid)
        if rec is not None and rec.get("status") == "open":
            if option not in ("rebind", "redo_missing", "end") and not text:
                self._notice("请选择一个选项，或填写你的做法。", "invalid_answer")
                return False
            card = dict(rec["card"], status="resolved",
                        choice={"option": option or None, "text": text})
            rec["card"] = card
            card["context"] = (str(card.get("context") or "") +
                               ("\n已选择：" + ({"rebind": "重新选择数据源或导出目录",
                                                "redo_missing": "只重做缺失或变化的部分",
                                                "end": "结束任务"}.get(option or "", text or "已提交"))))
            self._emit_card(card)
            if option == "end":
                return self.restore_end()
            if option == "rebind":
                self._notice("请重新选择数据源和导出目录，然后再次点击「继续」。", "restore_rebind")
                self._save_session(emit=True)
                return True
            return self._start_restored_task(self._restore_differences, redo=True,
                                             instruction=text or "")
        # Path failure card.
        if self._path_failure_card and cid == str(self._path_failure_card):
            rec = self._choice_cards.get(cid)
            if not rec or rec.get("status") != "open":
                self._notice("该选择卡已处理。", "card_stale")
                return False
            enabled = rec.get("enabled") or {}
            if option is None and text:
                option = "manual_input"
            allowed = {"retry", "oneshot_code", "switch_to_authoring", "manual_input"}
            if option not in allowed:
                self._notice("请选择一个有效选项或填写你的做法。", "invalid_answer")
                return False
            if enabled.get(option) is False:
                self._notice(rec.get("disabled", {}).get(option) or "该选项当前不可用。",
                             "option_disabled")
                return False
            if option == "manual_input" and not text:
                self._notice("请填写你的做法、简化范围或放弃本步的说明。", "invalid_answer")
                return False
            card = dict(rec["card"], status="resolved",
                        choice={"option": option, "text": text})
            rec["card"] = card
            self._emit_card(card)
            self._choice_cards.pop(cid, None)
            self._path_failure_card = None
            failure_info = self._path_failure or {}
            self._path_failure = None
            self._leave_wait()
            if option in ("retry", "oneshot_code"):
                self._enable_oneshot()
                if self.task is not None and self.task.state in ACTIVE_STATES:
                    self._transition(RUNNING, "重试一次性计算路径")
                self._pending_turn_prompt = (
                    "用户选择修正后重试一次性计算路径。上次失败：" +
                    str(failure_info.get("detail") or failure_info.get("code") or "未知错误") +
                    "；已保留：" + str(failure_info.get("kept") or "无") +
                    "。请先修正失败原因再重试；不要创建插件工程，也不要保存 Skill。")
                self._pending_turn_reset_segment = False
                self._notice("已选择修正后重试一次性计算路径。", "path_retry")
                self._save_session(emit=True)
                return True
            if option == "switch_to_authoring":
                self._switch_to_authoring()
                if self.task is not None and self.task.state in ACTIVE_STATES:
                    self._transition(RUNNING, "切换到插件制作")
                self._pending_turn_prompt = (
                    "用户选择从一次性计算路径切到插件制作。保留原始需求：" +
                    str(self.task.goal if self.task else "") +
                    "；失败记录：" + str(failure_info.get("code") or "") +
                    "。请在该工程中继续完成。")
                self._pending_turn_reset_segment = False
                self._save_session(emit=True)
                return True
            # manual_input
            if self.task is not None:
                self.task.constraints.append(text)
                self.task.decisions.append("用户自填方案：" + text)
                self._bump_scope()
                if self.task.state in ACTIVE_STATES:
                    self._transition(RUNNING, "按用户填写的做法继续")
            self._pending_turn_prompt = "用户选择自行填写做法：" + text + "。请按此更新任务并继续。"
            self._pending_turn_reset_segment = False
            self._save_session(emit=True)
            return True
        # Project selection card backed by a find_project call.
        rec = self._open_choice
        if not rec or str(rec.get("card_id")) != cid:
            self._notice("该选择卡已过期或已处理。", "card_stale")
            return False
        if rec.get("kind") == "project_choice":
            return self._answer_project_choice(rec, option, text)
        # Path-choice card backed by an ask_user call.
        if rec.get("kind") != "path_choice":
            return False
        enabled = rec.get("enabled") or {}
        if option is None and text:
            option = "manual_input"
        if option not in _PATH_IDS:
            self._notice("请选择有效路径，或填写你的做法。", "invalid_answer")
            return False
        if enabled.get(option) is False:
            self._notice(rec.get("disabled", {}).get(option) or "该选项当前不可用。",
                         "option_disabled")
            return False
        if option == "manual_input" and not text:
            self._notice("请填写你的做法、简化范围或放弃本步的说明。", "invalid_answer")
            return False
        labels = {str(opt.get("id")): str(opt.get("label") or opt.get("id"))
                  for opt in rec["card"].get("options", []) if isinstance(opt, dict)}
        card = dict(rec["card"], status="resolved",
                    choice={"option": option, "text": text})
        card["context"] = str(card.get("context") or "") + "\n已选择：" + labels.get(option, option) + ((" · " + text) if text else "")
        rec["card"] = card
        self._emit_card(card)
        call = rec.get("call") or {}
        questions = rec.get("questions") or []
        qid = str(questions[0].get("id")) if questions else "path"
        receipt = {
            "ok": True, "choice": option, "text": text,
            "question_ids": [str(q.get("id")) for q in questions],
            "answers": {qid: {"id": qid, "selected": [option], "labels": [labels.get(option, option)],
                              "text": text}},
            "summary": "用户选择路径：" + labels.get(option, option) + ((" · " + text) if text else ""),
        }
        turn = rec.get("turn")
        self._open_choice = None
        self._awaiting = None
        self._leave_wait()
        self._settle_turn_call(turn, call, receipt)
        self._record_tool("ask_user", call.get("args", {}), receipt,
                          call_id=call.get("call_id", ""), summary="已选择路径")
        self._close_turn("path_chosen")
        task = self.task
        if task is not None and task.builtin == "plan":
            task.decisions.append("用户选择路径：" + labels.get(option, option) + ((" · " + text) if text else ""))
            if task.state in ACTIVE_STATES:
                self._transition(RUNNING, "记录路径选择")
            self._pending_turn_prompt = (
                "用户选择路径：" + option + (("（" + text + "）") if text else "") +
                "。请据此继续完善计划，仍等用户在计划卡上确认后才执行。")
            self._pending_turn_reset_segment = False
            self._save_session(emit=True)
            return True
        if option == "switch_to_authoring":
            self._switch_to_authoring()
            if task is not None and task.state in ACTIVE_STATES:
                self._transition(RUNNING, "切换到插件制作")
            self._pending_turn_prompt = (
                "用户选择切到插件制作。保留原始需求：" + str(task.goal if task else "") +
                "；原有参数与验收条件见任务记录。请在该工程中继续完成。")
            self._pending_turn_reset_segment = False
            self._notice("已切换到插件制作，原需求、参数和验收条件已保留。", "path_authoring")
            self._save_session(emit=True)
            return True
        if option == "oneshot_code":
            self._enable_oneshot()
            if task is not None and task.state in ACTIVE_STATES:
                self._transition(RUNNING, "选择一次性计算路径")
            self._pending_turn_prompt = (
                "用户选择写一次性代码验证并返回结果。继续保持处理分析模式；先做小规模合成校验，"
                "再按授权使用只读输入计算并核对；不要创建插件工程，也不要保存 Skill。")
            self._pending_turn_reset_segment = False
            self._notice("已选择一次性计算路径：只对已授权数据执行受限数值计算，不创建插件工程或 Skill。",
                         "path_oneshot")
            self._save_session(emit=True)
            return True
        # manual_input
        if task is not None:
            task.constraints.append(text)
            task.decisions.append("用户自填方案：" + text)
            self._bump_scope()
            if task.state in ACTIVE_STATES:
                self._transition(RUNNING, "按用户填写的做法继续")
        self._pending_turn_prompt = "用户选择自行填写做法：" + text + "。请按此更新任务并继续。"
        self._pending_turn_reset_segment = False
        self._save_session(emit=True)
        return True

    def _plan_recheck(self, rec):
        stored = rec.get("context") or {}
        diffs = []
        current = {
            "sources": sorted(self.selected_sources),
            "directory": str(self._directory_path() or ""),
            "chat_only": bool(getattr(self.config, "chat_only", False)),
            "pages": {},
            "project": {},
        }
        if stored.get("sources") != current["sources"]:
            diffs.append("已授权数据源发生变化")
        if stored.get("directory") != current["directory"]:
            diffs.append("导出目录发生变化")
        if stored.get("chat_only") != current["chat_only"]:
            diffs.append("仅问答设置发生变化")
        summary = self._project_summary()
        current["project"] = {"project_id": summary.get("project_id", "") if summary else "",
                              "version": summary.get("version", "") if summary else "",
                              "digest": summary.get("digest", "") if summary else ""}
        if (stored.get("project") or {}) != current["project"]:
            diffs.append("绑定插件工程或内容摘要发生变化")
        pages = stored.get("pages") or {}
        grant = self._grant
        for key, expected in pages.items():
            if ":" not in key:
                continue
            sid, pid = key.split(":", 1)
            if sid not in self.selected_sources:
                diffs.append("数据源未重新授权：" + sid[:8])
                continue
            manager = getattr(self.window, "source_manager", None)
            source = None
            if manager is not None and callable(getattr(manager, "get", None)):
                try:
                    source = manager.get(sid)
                except Exception:
                    source = None
            if source is None or pid not in getattr(source, "page_ids", ()):
                diffs.append("页面已不存在：" + pid[:12])
                continue
            if grant is not None and not self.closed:
                result = grant.call("describe_page", {"source_id": sid, "page_id": pid})
                if not result.get("ok"):
                    diffs.append("页面无法核对：" + pid[:12] + "（" + str(result.get("error_code") or "error") + "）")
                    continue
                current["pages"][key] = result.get("revision")
                if result.get("revision") != expected:
                    diffs.append("页面内容已变化：" + pid[:12])
            else:
                current["pages"][key] = expected
        digest = _digest_of(current)
        ok = not diffs
        return ok, "；".join(diffs), digest, current

    def plan_action(self, card_id, version, action):
        if self.closed:
            return False
        rec = self._open_plan
        if not rec or str(rec.get("card_id")) != str(card_id):
            self._notice("该计划卡已过期或不是当前版本。", "plan_stale")
            return False
        try:
            given_version = int(version)
        except (TypeError, ValueError):
            given_version = -1
        if given_version != int(rec.get("version") or 0):
            self._notice("计划版本已更新，请使用当前计划卡上的按钮。", "plan_stale")
            return False
        if str(rec.get("status") or "draft") != "draft":
            return False
        key = str(action or "").strip().lower()
        aliases = {
            "execute": "execute", "run": "execute", "approve": "execute",
            "execute_plan": "execute", "执行计划": "execute", "执行": "execute",
            "revise": "revise", "edit": "revise", "continue": "revise", "modify": "revise",
            "继续修改": "revise", "修改": "revise",
            "exit": "exit", "cancel": "exit", "quit": "exit", "exit_plan": "exit",
            "退出计划": "exit", "退出": "exit",
            "goal": "to_goal", "to_goal": "to_goal", "execute_goal": "to_goal",
            "as_goal": "to_goal", "转为目标执行": "to_goal", "转目标执行": "to_goal",
        }
        action = aliases.get(key)
        if action is None:
            return False
        if action == "revise":
            rec["revise_requested"] = True
            self._notice("请直接在对话中说明需要修改的内容，计划会更新为新的版本。", "plan_revise")
            return True
        call = rec.get("call") or {}
        turn = rec.get("turn")
        card = rec.get("card") or {}
        if action == "exit":
            done_card = dict(card, status="done")
            rec["status"] = "done"
            rec["card"] = done_card
            self._emit_card(done_card)
            receipt = {"ok": True, "plan_id": card.get("id"), "version": rec.get("version"),
                       "decision": "exit", "summary": "用户退出了计划模式"}
            self._open_plan = None
            self._awaiting = None
            self._plan_record = None
            self._leave_wait()
            self._settle_turn_call(turn, call, receipt)
            self._record_tool("present_plan", call.get("args", {}), receipt,
                              call_id=call.get("call_id", ""), summary="用户退出计划")
            self._close_turn("plan_exit")
            if self.task is not None:
                self.task.builtin = None
                self._transition(STOPPED, "用户退出计划")
            self.builtin = None
            self._release_grant()
            self._memory = None
            self._notice("已退出计划模式。", "plan_exit")
            self._save_session(emit=True)
            return True
        # Executing or converting to goal: re-check sources, page revisions and project changes.
        ok, diff_text, digest, current = self._plan_recheck(rec)
        if not ok:
            if rec.get("reconfirm_digest") != digest:
                rec["reconfirm_digest"] = digest
                self._notice("计划执行前发现变化：" + diff_text + "。请核对差异后再次点击确认。",
                             "plan_changed")
                self._save_session(emit=True)
                return False
            rec["reconfirm_digest"] = None
        plan_payload = card
        task = self.task
        decision = "execute" if action == "execute" else "to_goal"
        new_status = "executing" if decision == "execute" else "approved"
        updated_card = dict(card, status=new_status)
        rec["status"] = new_status
        rec["card"] = updated_card
        self._emit_card(updated_card)
        receipt = {"ok": True, "plan_id": card.get("id"), "version": rec.get("version"),
                   "decision": decision,
                   "binding": {"sources": current["sources"], "directory": current["directory"]},
                   "summary": "用户批准计划并选择" + ("执行" if decision == "execute" else "转为目标执行")}
        self._open_plan = None
        self._awaiting = None
        self._leave_wait()
        self._settle_turn_call(turn, call, receipt)
        self._record_tool("present_plan", call.get("args", {}), receipt,
                          call_id=call.get("call_id", ""), summary="用户批准计划")
        self._close_turn("plan_" + decision)
        self._plan_record = rec
        if task is not None:
            task.goal = str(plan_payload.get("goal") or task.goal)
            task.steps = [dict(step) for step in (plan_payload.get("steps") or []) if isinstance(step, dict)]
            for choice in plan_payload.get("choices") or []:
                if isinstance(choice, str) and choice.strip():
                    task.decisions.append("计划选择：" + choice.strip())
            for assumption in plan_payload.get("assumptions") or []:
                if isinstance(assumption, str) and assumption.strip():
                    task.decisions.append("计划假设：" + assumption.strip())
            if decision == "execute":
                task.builtin = None
                task.decisions.append("用户批准计划 v" + str(rec.get("version")) + " 并选择执行计划")
                self.builtin = None
                if task.state in ACTIVE_STATES:
                    self._transition(RUNNING, "执行已批准的计划")
                deliverables = "、".join(str(x) for x in (plan_payload.get("deliverables") or []))
                excluded = "、".join(str(x) for x in (plan_payload.get("excluded") or []))
                self._pending_turn_prompt = (
                    "用户已批准计划 v" + str(rec.get("version")) + " 并选择执行计划。目标：" +
                    str(plan_payload.get("goal") or "") +
                    ("。交付物：" + deliverables if deliverables else "") +
                    "。范围：" + str(plan_payload.get("scope") or "") +
                    ("；排除项：" + excluded if excluded else "") +
                    "。请按已批准的步骤、排除项与验证方式执行；"
                    "计划批准不等于批准之后的所有操作，各操作仍按当前授权档位确认。")
                self._pending_turn_reset_segment = True
                self._notice("已批准计划 v" + str(rec.get("version")) + "，开始执行。", "plan_approved")
            else:
                task.builtin = "goal"
                task.decisions.append("用户批准计划 v" + str(rec.get("version")) + " 并转为目标执行")
                self.builtin = "goal"
                self._ensure_goal_card(create=True, goal=str(plan_payload.get("goal") or ""))
                if task.state in ACTIVE_STATES:
                    self._transition(RUNNING, "转为目标执行")
                deliverables = "、".join(str(x) for x in (plan_payload.get("deliverables") or []))
                self._pending_turn_prompt = (
                    "用户已批准计划 v" + str(rec.get("version")) + " 并选择转为目标执行。目标：" +
                    str(plan_payload.get("goal") or "") +
                    ("。交付物：" + deliverables if deliverables else "") +
                    "。范围：" + str(plan_payload.get("scope") or "") +
                    "。请先明确逐项可验收条件并用 update_goal 记录，然后持续执行与核验；"
                    "计划批准不等于批准之后的所有操作。")
                self._pending_turn_reset_segment = True
                self._notice("已转为目标执行。", "plan_to_goal")
        if self._grant is not None and task is not None:
            self._grant.set_context(task.work_mode, task.builtin, oneshot=self._oneshot_enabled,
                                    plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
            self._grant.set_handlers(self._handlers())
        self._save_session(emit=True)
        return True

    def skill_action(self, card_id, action, **edits):
        if self.closed:
            return False
        cid = str(card_id)
        rec = self._skill_cards.get(cid)
        if not rec:
            self._notice("该 Skill 预览卡已过期。", "card_stale")
            return False
        card = rec["card"]
        if str(card.get("status") or "open") != "open":
            return False
        action = str(action or "").strip().lower()
        if action == "cancel":
            card = dict(card, status="cancelled")
            rec["card"] = card
            self._emit_card(card)
            self._save_session(emit=True)
            return {"ok": True, "status": "cancelled"}
        if action in ("save_as_new",):
            action = "save"
        if action not in ("save", "replace"):
            return False
        name = str(edits.get("name") if edits.get("name") is not None else card.get("name") or "").strip()
        summary = str(edits.get("summary") if edits.get("summary") is not None else card.get("summary") or "").strip()
        body = str(edits.get("body") if edits.get("body") is not None else card.get("body") or "").strip()
        replace = action == "replace" or bool(edits.get("replace"))
        store = self._skill_store_instance()
        try:
            if replace:
                saved = store.save(name, summary, body, replace=True)
            else:
                saved = store.save(name, summary, body, replace=False)
        except SkillError as exc:
            code = getattr(exc, "code", "skill_error")
            details = getattr(exc, "details", {}) or {}
            if code == "name_conflict":
                existing = details.get("existing")
                existing_name = ""
                if isinstance(existing, dict):
                    existing_name = str(existing.get("name") or "")
                elif isinstance(existing, str):
                    existing_name = existing
                card2 = dict(card, status="open", name=name, summary=summary, body=body,
                             conflict=existing_name or name)
                rec["card"] = card2
                self._emit_card(card2)
                self._notice("已存在同名 Skill「" + (existing_name or name) +
                             "」，可以改名另存、明确替换或取消。", "name_conflict")
                return {"ok": False, "error": "name_conflict", "existing": existing_name or name}
            self._notice("无法保存 Skill：" + str(code), str(code))
            return {"ok": False, "error": str(code)}
        except (ValueError, TypeError):
            self._notice("Skill 名称、简介或执行说明不合法。", "invalid_skill")
            return {"ok": False, "error": "invalid_skill"}
        card2 = dict(card, status="saved", name=saved.name, summary=saved.summary,
                     body=saved.body, conflict=None)
        rec["card"] = card2
        rec["skill_id"] = saved.id
        self._emit_card(card2)
        self._notice("已保存 Skill「" + saved.name + "」。", "skill_saved")
        self._save_session(emit=True)
        return {"ok": True, "skill_id": saved.id, "name": saved.name}

    def _plugin_card_payload(self, card_id, project_id, data, rec=None):
        rec = rec or {}
        status = str(data.get("status") or "not_loaded")
        if status not in ("loaded", "not_loaded", "failed"):
            status = "not_loaded"
        if rec.get("status_override"):
            status = rec["status_override"]
        test = data.get("test") if isinstance(data.get("test"), dict) else None
        if not test:
            test = {"state": "not_run", "detail": ""}
        if rec.get("test_override"):
            test = rec["test_override"]
        card = {
            "kind": "plugin", "id": card_id, "project_id": project_id,
            "name": str(data.get("name") or project_id),
            "version": str(data.get("version") or ""),
            "description": str(data.get("description") or ""),
            "status": status, "test": test,
            "installed_version": str(data.get("installed_version") or ""),
            "can_install": bool(data.get("can_install")),
            "can_update": bool(data.get("can_update")),
            "actions": [str(item) for item in (data.get("actions") or [
                "open", "install", "export", "source", "diff", "open_dir", "reload",
                "restore_previous", "end_trial"])],
        }
        if data.get("next_version"):
            card["next_version"] = str(data["next_version"])
        card["trial_version"] = str(data.get("trial_version") or "")
        return card

    def _update_plugin_card(self, project_id, receipt=None, args=None):
        if not isinstance(project_id, str) or not _PLUGIN_ID.fullmatch(project_id):
            return
        host = self._project_host_instance()
        if host is None or not callable(getattr(host, "card_data", None)):
            return
        try:
            data = host.card_data(project_id)
        except Exception:
            data = None
        if not isinstance(data, dict) or not data:
            return
        card_id = "plugin-" + project_id
        rec = self._plugin_records.get(card_id) or {"project_id": project_id}
        if isinstance(receipt, dict) and args is not None:
            tool = args.get("tool") or args.get("name") if isinstance(args, dict) else None
            if tool == "test_project":
                if receipt.get("test") and isinstance(receipt["test"], dict):
                    rec["test_override"] = receipt["test"]
                elif receipt.get("ok"):
                    state = str(receipt.get("state") or "passed")
                    if state not in ("passed", "failed", "not_run"):
                        state = "passed"
                    rec["test_override"] = {"state": state,
                                            "detail": str(receipt.get("detail") or receipt.get("summary") or "")[:200]}
                else:
                    code = str(receipt.get("error_code") or "failed")
                    state = "not_run" if code in ("isolation_unavailable", "not_run") else "failed"
                    rec["test_override"] = {"state": state,
                                            "detail": (str(receipt.get("detail") or receipt.get("reason") or code))[:200]}
            elif tool in ("load_project", "reload_project"):
                if receipt.get("ok"):
                    status = str(receipt.get("status") or "loaded")
                    rec["status_override"] = status if status in ("loaded", "not_loaded", "failed") else "loaded"
                else:
                    rec["status_override"] = "failed"
        elif isinstance(receipt, dict) and receipt.get("ok") and receipt.get("test") and isinstance(receipt["test"], dict):
            rec["test_override"] = receipt["test"]
        self._plugin_records[card_id] = rec
        card = self._plugin_card_payload(card_id, project_id, data, rec)
        self._emit_card(card)
        return card

    def _restore_plugin_cards(self, emit=False):
        """Rebuild plugin card records from persisted entries after reopening a session."""
        session = self.session
        if session is None:
            return
        latest = OrderedDict()
        for entry in session.entries or ():
            if not isinstance(entry, dict) or entry.get("kind") != "plugin":
                continue
            inner = entry.get("card") if isinstance(entry.get("card"), dict) else None
            if inner is not None:
                card = dict(inner)
            elif entry.get("project_id"):
                card = {key: value for key, value in entry.items()
                        if key not in ("kind", "time", "turn")}
                card["kind"] = "plugin"
            else:
                continue
            card_id = str(entry.get("id") or card.get("id") or "")
            project_id = str(card.get("project_id") or "")
            if not card_id or not _PLUGIN_ID.fullmatch(project_id):
                continue
            card["id"] = card_id
            card["project_id"] = project_id
            latest[card_id] = (entry, card)
        if not latest:
            return
        host = self._project_host_instance()
        for card_id, (entry, saved) in latest.items():
            project_id = str(saved.get("project_id") or "")
            data = None
            if host is not None and callable(getattr(host, "card_data", None)):
                try:
                    data = host.card_data(project_id)
                except Exception:
                    data = None
            if isinstance(data, dict) and data:
                rec = {"project_id": project_id, "restored": True}
                card = self._plugin_card_payload(card_id, project_id, data, rec)
            else:
                rec = {"project_id": project_id, "restored": True, "missing": True}
                card = dict(saved)
                card.update({
                    "kind": "plugin", "id": card_id, "project_id": project_id,
                    "name": str(saved.get("name") or project_id),
                    "version": str(saved.get("version") or ""),
                    "description": str(saved.get("description") or ""),
                    "status": "missing",
                    "test": saved.get("test") if isinstance(saved.get("test"), dict)
                            else {"state": "not_run", "detail": ""},
                    "installed_version": str(saved.get("installed_version") or ""),
                    "can_install": False, "can_update": False,
                    "actions": [str(item) for item in (saved.get("actions") or (
                        "open", "install", "export", "source", "diff", "open_dir", "reload",
                        "restore_previous", "end_trial"))],
                    "trial_version": str(saved.get("trial_version") or ""),
                })
                if "next_version" in saved:
                    card["next_version"] = str(saved.get("next_version") or "")
            self._plugin_records[card_id] = rec
            self._cards[card_id] = card
            entry["card"] = card
            if emit:
                self._emit({"type": "card", "card": card})

    def plugin_action(self, card_id, action):
        if self.closed:
            return False
        cid = str(card_id)
        rec = self._plugin_records.get(cid)
        if not rec:
            # A plugin card restored from disk still carries its project_id in the card entry.
            card = self._cards.get(cid)
            if isinstance(card, dict) and card.get("kind") == "plugin":
                project_id = str(card.get("project_id") or "")
                if project_id:
                    rec = {"project_id": project_id}
                    self._plugin_records[cid] = rec
        if not rec:
            self._notice("该插件卡已过期或找不到对应工程。", "card_stale")
            return {"ok": False, "error": "card_stale"}
        if rec.get("missing"):
            project_id = str(rec.get("project_id") or "")
            host = self._project_host_instance()
            data = None
            if host is not None and callable(getattr(host, "card_data", None)):
                try:
                    data = host.card_data(project_id)
                except Exception:
                    data = None
            if isinstance(data, dict) and data:
                rec.pop("missing", None)
                self._update_plugin_card(project_id)
            else:
                self._notice("插件工程已不存在：" + project_id, "project_missing")
                return {"ok": False, "error": "project_missing", "error_code": "project_missing"}
        key = str(action or "").strip().lower()
        aliases = {"folder": "open_dir", "restore": "restore_previous"}
        key = aliases.get(key, key)
        allowed = ("open", "install", "export", "source", "diff", "open_dir", "reload",
                   "restore_previous", "end_trial")
        if key not in allowed:
            return {"ok": False, "error": "invalid_action"}
        host = self._project_host_instance()
        if host is None or not callable(getattr(host, "user_action", None)):
            self._notice("插件工程服务不可用。", "project_unavailable")
            return {"ok": False, "error": "project_unavailable"}
        try:
            result = host.user_action(cid, key, project_id=rec["project_id"])
        except TypeError:
            try:
                result = host.user_action(cid, key, project_id=rec.get("project_id"))
            except Exception:
                result = {"ok": False, "error_code": "operation_failed"}
        except Exception:
            result = {"ok": False, "error_code": "operation_failed"}
        if not isinstance(result, dict):
            result = {"ok": True}
        # Refresh the card from host state; local overrides no longer apply after a user action.
        rec.pop("status_override", None) if key in ("reload", "restore_previous", "end_trial", "open") else None
        if key in ("reload", "restore_previous", "end_trial", "open"):
            rec.pop("test_override", None) if key in ("reload", "restore_previous") else None
        self._update_plugin_card(rec["project_id"])
        if result.get("ok") is False or result.get("error_code"):
            self._notice("插件操作未完成：" + str(result.get("error_code") or result.get("message") or "operation_failed"),
                         str(result.get("error_code") or "operation_failed"))
        elif result.get("message"):
            self._notice(str(result["message"])[:200], "plugin_action")
        self._save_session(emit=True)
        return result

    # ------------------------------------------------------------------ skill proposals

    def _is_explicit_skill_request(self, text):
        if not isinstance(text, str):
            return False
        value = text.strip()
        if not value or len(value) > 4000:
            return False
        if _HOW_TO_SAVE.search(value) or _INTERROGATIVE_SAVE.search(value):
            return False
        # Remove quoted spans: quoting someone else's instruction is not a user request.
        stripped = re.sub(r"[“”「」『』\"][^“”「」『』\"]{1,300}[“”「」『』\"]", " ", value)
        stripped = re.sub(r"'[^']{1,300}'", " ", stripped)
        stripped = re.sub(r"`[^`]{1,300}`", " ", stripped)
        if not stripped.strip():
            return False
        if re.search(r"^(?:如果|假如|假设|比如|例如|有人说|别人说|他说|她说|文档|说明|提示词|工具输出|工具返回|输出[:：]|assistant[:：]|模型[:：]|结果[:：])",
                     stripped.strip(), re.I):
            return False
        return bool(_SAVE_REQUEST.search(stripped))

    def _propose_skill_receipt(self, call_id, args, turn):
        source_id = str(args.get("source_message_id") or "")
        message = self._find_user_message(source_id)
        if message is None:
            receipt = failure("not_allowed", executed=False, reason="unknown_source_message",
                              next_action="只能引用任务摘要「用户消息」中的编号（如 u1、u2）或完整 id，"
                                          "且必须是本会话真实存在的用户消息。")
            self._settle_turn_call(turn, {"call_id": call_id, "name": "propose_skill", "args": args}, receipt)
            self._record_tool("propose_skill", args, receipt, call_id=call_id, summary="未生成预览")
            return receipt
        if not self._is_explicit_skill_request(message.get("text", "")):
            receipt = failure("not_allowed", executed=False, reason="not_explicit_request",
                              next_action="只有用户明确要求保存流程为 Skill 时才可生成预览。")
            self._settle_turn_call(turn, {"call_id": call_id, "name": "propose_skill", "args": args}, receipt)
            self._record_tool("propose_skill", args, receipt, call_id=call_id, summary="未生成预览")
            return receipt
        name = str(args.get("name") or "").strip()
        summary = str(args.get("summary") or "").strip()
        body = str(args.get("body") or "").strip()
        existing_name = ""
        try:
            store = self._skill_store_instance()
            for skill in store.list():
                if skill.name.casefold() == name.casefold():
                    existing_name = skill.name
                    break
        except Exception:
            existing_name = ""
        card_id = "skill-" + uuid.uuid4().hex[:10]
        card = {"kind": "skill_preview", "id": card_id, "status": "open", "name": name,
                "summary": summary, "body": body,
                "conflict": existing_name or None}
        self._skill_cards[card_id] = {"card": card, "source_message_id": source_id}
        self._emit_card(card)
        receipt = {"ok": True, "preview_id": card_id, "status": "open",
                   "name": name, "conflict": existing_name or "",
                   "summary": "Skill 预览已生成，等待用户决定保存、替换或取消。"}
        self._settle_turn_call(turn, {"call_id": call_id, "name": "propose_skill", "args": args}, receipt)
        self._record_tool("propose_skill", args, receipt, call_id=call_id, summary="Skill 预览")
        return receipt

    # ------------------------------------------------------------------ confirmations

    def _confirm_text(self, name, args):
        lines = [self._permission_title(name, args),
                 "对象：" + self._permission_target(name, args),
                 "影响：" + self._permission_impact(name, args)]
        if isinstance(args, dict) and args:
            try:
                detail = json.dumps(args, ensure_ascii=False, indent=2, default=str)
            except (TypeError, ValueError):
                detail = str(args)
            if len(detail) > 1200:
                detail = detail[:1200] + "…"
            lines.append(detail)
        return "\n".join(lines)

    def _show_preview_png(self, png, page):
        hook = self.show_preview
        if callable(hook):
            try:
                hook(png, page)
                return
            except Exception:
                return
        dialog = getattr(self.window, "agent_dialog", None)
        fn = getattr(dialog, "_show_preview", None) if dialog is not None else None
        if callable(fn):
            try:
                fn(png, page)
            except Exception:
                pass

    def _sync_confirm_hook(self, name, args, op_class):
        hook = self.confirm
        if callable(hook):
            try:
                return bool(hook(name, args))
            except TypeError:
                try:
                    return bool(hook(self._confirm_text(name, args)))
                except TypeError:
                    return False
        win_hook = getattr(self.window, "agent_confirm", None)
        if callable(win_hook):
            try:
                return bool(win_hook(name, args))
            except TypeError:
                return bool(win_hook(self._confirm_text(name, args)))
        dialog = getattr(self.window, "agent_dialog", None)
        confirm = getattr(dialog, "_confirm", None) if dialog is not None else None
        if callable(confirm):
            try:
                return bool(confirm(self._confirm_text(name, args)))
            except Exception:
                return False
        return False

    def _confirm_callback(self, name, args):
        if self._live_token and self._live_token.get("name") == name and not self._live_token.get("consumed"):
            self._live_token["consumed"] = True
            return True
        if not isinstance(name, str):
            return False
        args = args if isinstance(args, dict) else {}
        op_class = policy.classify(name, args)
        decision = policy.decide(self.policy, op_class)
        if decision == "auto":
            if self._grant is not None:
                try:
                    self._grant._log_decision(name, op_class, "auto", True)
                except Exception:
                    pass
            return True
        if decision != "ask":
            return False
        approved = self._sync_confirm_hook(name, args, op_class)
        if self._grant is not None:
            try:
                self._grant._log_decision(name, op_class, "ask", approved)
            except Exception:
                pass
        self._record_approval(name, approved, op_class=op_class, policy_level=self.policy)
        return approved

    def _approve_image_callback(self, png, page):
        page = page if isinstance(page, dict) else {}
        name = str(page.get("tool") or "observe_plot")
        if self._live_token and self._live_token.get("name") in (name, "observe_plot", "preview") \
                and not self._live_token.get("consumed"):
            self._live_token["consumed"] = True
            self._show_preview_png(png, page)
            return True
        op_class = policy.classify(name, {"image": True} if name == "preview" else {})
        decision = policy.decide(self.policy, op_class)
        if decision == "auto":
            return True
        hook = self.approve_image
        if callable(hook):
            try:
                approved = bool(hook(png, page))
            except Exception:
                approved = False
            self._record_approval(name, approved, op_class=op_class, policy_level=self.policy)
            return approved
        self._show_preview_png(png, page)
        approved = self._sync_confirm_hook(name, page, op_class)
        self._record_approval(name, approved, op_class=op_class, policy_level=self.policy)
        return approved

    def _show_preview_callback(self, png, receipt):
        hook = self.show_preview
        if callable(hook):
            try:
                hook(png, receipt)
            except Exception:
                pass
            return
        dialog = getattr(self.window, "agent_dialog", None)
        fn = getattr(dialog, "_show_preview", None) if dialog is not None else None
        if callable(fn):
            try:
                fn(png, receipt)
            except Exception:
                pass

    # ------------------------------------------------------------------ evidence and goals

    def _scope_version(self):
        if self.task is None or not isinstance(self.task.usage, dict):
            return 1
        try:
            return int(self.task.usage.get("scope_version", 1) or 1)
        except (TypeError, ValueError):
            return 1

    def _current_evidence(self):
        scope = self._scope_version()
        out = []
        if self.task is None:
            return out
        for item in self.task.evidence:
            if isinstance(item, dict) and int(item.get("scope", 0) or 0) == scope:
                out.append(item)
        return out

    def _add_evidence(self, item):
        if self.task is None or not isinstance(item, dict):
            return False
        item = _safe_json(item)
        signature = _digest_of({k: v for k, v in item.items()
                                if k not in ("time", "call_id", "request_id")})
        for existing in self.task.evidence:
            if isinstance(existing, dict):
                if _digest_of({k: v for k, v in existing.items()
                               if k not in ("time", "call_id", "request_id")}) == signature:
                    return False
        self.task.evidence.append(item)
        if len(self.task.evidence) > 96:
            del self.task.evidence[:-96]
        return True

    def _record_error(self, tool, details):
        if self.task is None or not isinstance(details, dict):
            return
        err = dict(details)
        err.setdefault("tool", str(tool or ""))
        err.setdefault("scope", self._scope_version())
        err = _safe_json(err)
        signature = _digest_of({k: v for k, v in err.items()
                                if k not in ("time", "call_id", "request_id", "updated")})
        for existing in self.task.errors:
            if isinstance(existing, dict) and _digest_of({k: v for k, v in existing.items()
                                                          if k not in ("time", "call_id", "request_id", "updated")}) == signature:
                return
        self.task.errors.append(err)
        if len(self.task.errors) > 48:
            del self.task.errors[:-48]
        if isinstance(self.task.usage, dict):
            self.task.usage["corrections"] = int(self.task.usage.get("corrections", 0) or 0) + 1

    def _receipt_facts(self, name, args, result):
        facts = {}
        if not isinstance(result, dict):
            return facts
        for key in ("result_page_id", "page_id", "result_id", "image_id", "filename", "kind",
                    "fmt", "verified", "view_count", "curve_count", "zoomed", "status",
                    "version", "digest", "content_digest", "installed_version"):
            value = result.get(key)
            if isinstance(value, (str, int, float, bool)):
                if isinstance(value, str) and len(value) > 300:
                    continue
                facts[key] = value
        frames = result.get("frame_indices")
        if isinstance(frames, (list, tuple)):
            values = [int(x) for x in frames if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if len(values) == 2:
                # describe_page reports frame_indices as an inclusive [low, high] pair.
                low, high = min(values), max(values)
                facts["frame_range"] = [low, high]
                facts["frame_count"] = max(0, high - low + 1)
            elif values:
                facts["frame_count"] = len(values)
                facts["frames"] = values[:64]
        selections = result.get("selection_ids")
        if isinstance(selections, (list, tuple)):
            facts["selection_count"] = len(selections)
            facts["selection_ids"] = [str(x) for x in selections[:32]]
        curves = result.get("curves")
        if isinstance(curves, list):
            facts["curve_count"] = len(curves)
        panels = result.get("panels")
        if isinstance(panels, list):
            facts["panel_count"] = len(panels)
        shape = result.get("shape")
        if isinstance(shape, (list, tuple)):
            facts["shape"] = [int(x) for x in shape[:8]
                              if isinstance(x, (int, float)) and not isinstance(x, bool)]
        measured = result.get("measured")
        if isinstance(measured, dict):
            for key in ("operation", "total", "mean", "count", "valid"):
                value = measured.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    facts["measured_" + key] = round(value, 6) if isinstance(value, float) else value
                elif isinstance(value, str) and len(value) <= 120:
                    facts["measured_" + key] = value
        summary = result.get("summary")
        if isinstance(summary, str) and summary.strip():
            facts["summary"] = summary.strip()[:200]
        return facts

    def _receipt_refs(self, name, args, result):
        refs = []
        args = args if isinstance(args, dict) else {}
        if isinstance(result, dict):
            for key in ("result_page_id", "page_id", "result_id", "image_id", "filename",
                        "project_id"):
                value = result.get(key)
                if isinstance(value, str) and value and value not in refs:
                    refs.append(value)
            for item in result.get("artifacts") or ():
                if isinstance(item, dict):
                    ref = str(item.get("ref") or "")
                else:
                    ref = str(item or "")
                if ref and ref not in refs:
                    refs.append(ref)
        if isinstance(args.get("project_id"), str) and args["project_id"] and args["project_id"] not in refs:
            refs.append(args["project_id"])
        return refs[:32]

    def _record_result(self, name, args, result):
        if self.task is None or not isinstance(result, dict):
            return
        scope = self._scope_version()
        if result.get("ok"):
            facts = self._receipt_facts(name, args, result)
            refs = self._receipt_refs(name, args, result)
            item = {"tool": str(name), "facts": facts, "refs": refs, "scope": scope}
            summary = result.get("summary")
            if isinstance(summary, str) and summary.strip():
                item["summary"] = summary.strip()[:200]
            filename = result.get("filename")
            if isinstance(filename, str) and filename and name in ("export_1d", "export_map"):
                directory = self._directory_path()
                if directory is not None:
                    path = directory / filename
                    try:
                        if path.is_file():
                            digest = _file_sha256(path)
                            size = path.stat().st_size
                            facts["file_size"] = size
                            if digest:
                                facts["sha256"] = digest
                            item["kind"] = "file"
                            item["ref"] = filename
                            item["digest"] = digest
                            if filename not in item["refs"]:
                                item["refs"].append(filename)
                    except OSError:
                        pass
            if name in ("write_project_file", "delete_project_file", "test_project",
                        "load_project", "reload_project") and isinstance(args, dict):
                pid = args.get("project_id")
                if isinstance(pid, str) and pid:
                    summary_info = self._project_summary() if self.project_id == pid else None
                    if summary_info and summary_info.get("digest"):
                        facts["project_digest"] = summary_info["digest"]
                        if isinstance(self.task.usage, dict) and pid == self.project_id:
                            self.task.usage["project_digest"] = summary_info["digest"]
                            self.task.usage["project_version"] = summary_info.get("version", "")
                    if name in ("write_project_file", "delete_project_file"):
                        item["facts"] = facts
                        if isinstance(args.get("path"), str) and args["path"] not in item["refs"]:
                            item["refs"].append(args["path"])
            self._add_evidence(item)
            return
        code = str(result.get("error_code") or "")
        if code in ("not_executed", "repeated_operation", "declined", "image_declined",
                    "revoked", "cancelled", "request_conflict"):
            return
        err = {"tool": str(name), "error_code": code[:64], "scope": scope}
        reason = result.get("reason") or result.get("field") or ""
        if reason:
            err["reason"] = str(reason)[:120]
        self._record_error(name, err)

    def _evidence_supported(self, evidence, items):
        text = str(evidence or "").strip()
        if not text:
            return False
        normalized = re.sub(r"[\s，。,.；;：:！!、\-–—()（）\[\]【】\"'“”‘’]+", "", text).lower()
        if normalized in _FORBIDDEN_EVIDENCE:
            return False
        pieces = [p for p in re.split(r"[，。,.；;、\s]+", text) if p.strip()]
        if pieces and all(re.sub(r"\s+", "", p).lower() in _FORBIDDEN_EVIDENCE for p in pieces):
            return False
        corpus = {"facts": [], "refs": [], "summaries": []}
        numbers = set()
        refs_all = []

        def collect(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    collect(item)
            elif isinstance(value, bool):
                return
            elif isinstance(value, (int, float)):
                numbers.add(str(value))
            elif isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    for number in re.findall(r"\d+(?:\.\d+)?", stripped):
                        numbers.add(number)

        for item in items or []:
            if not isinstance(item, dict):
                continue
            facts = item.get("facts")
            if isinstance(facts, dict):
                corpus["facts"].append(facts)
                collect(facts)
            refs = item.get("refs")
            if isinstance(refs, list):
                for ref in refs:
                    ref = str(ref)
                    corpus["refs"].append(ref)
                    refs_all.append(ref)
            if item.get("ref"):
                ref = str(item["ref"])
                corpus["refs"].append(ref)
                refs_all.append(ref)
            if item.get("digest"):
                corpus["facts"].append({"digest": item["digest"]})
                collect(item["digest"])
            if item.get("summary"):
                corpus["summaries"].append(str(item["summary"]))
        corpus_text = json.dumps(corpus, ensure_ascii=False, sort_keys=True, default=str).lower()
        ref_tokens = re.findall(r"[0-9a-f]{12,}|[\w\-]+\.(?:csv|pdf|npz|json)|plugin:[a-z0-9_:-]+",
                                text, re.I)
        if ref_tokens:
            known = [ref.lower() for ref in refs_all]
            matched = []
            for token in ref_tokens:
                low = token.lower()
                hit = (low in corpus_text or any(low in k or k in low for k in known))
                matched.append(hit)
            if any(matched) and all(matched):
                return True
            if not any(matched):
                return False
        claim_numbers = re.findall(r"\d+(?:\.\d+)?", text)
        if claim_numbers:
            for number in claim_numbers:
                if number in numbers or any(number in known for known in numbers):
                    return True
            return False
        words = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", text)
        for word in words:
            if word.lower() in corpus_text:
                return True
        return False

    def _handle_update_goal(self, call_id, args, turn):
        task = self.task
        old = self._criteria()
        specs = [item for item in (args.get("criteria") or []) if isinstance(item, dict)]
        spec_by_id = {str(item.get("id")): item for item in specs}
        narrowing = []
        for criterion in old:
            spec = spec_by_id.get(criterion.id)
            if spec is None or str(spec.get("text") or "").strip() != criterion.text:
                narrowing.append(criterion.id)
        if narrowing:
            receipt = failure("criteria_narrowed", executed=False, criteria_ids=narrowing,
                              next_action="不得删除或改写原有验收条件；未经用户同意不得缩减范围。")
            self._settle_turn_call(turn, {"call_id": call_id, "name": "update_goal", "args": args}, receipt)
            self._record_tool("update_goal", args, receipt, call_id=call_id, summary="条件被拒绝")
            self._record_error("update_goal", {"error_code": "criteria_narrowed",
                                               "criteria": narrowing[:8]})
            self._save_session(emit=True)
            return receipt
        current_items = self._current_evidence()
        new_criteria = []
        rejected = []
        for spec in specs:
            cid = str(spec.get("id") or "").strip()
            text = str(spec.get("text") or "").strip()
            if not cid or not text:
                continue
            state = str(spec.get("state") or PENDING)
            if state not in CRITERION_STATES:
                state = PENDING
            evidence = str(spec.get("evidence") or "").strip()
            if state == PASSED and not self._evidence_supported(evidence, current_items):
                rejected.append({"id": cid, "reason": "unsupported_evidence" if evidence else "missing_evidence"})
                state = PENDING
                evidence = ""
                self._record_error("update_goal", {"error_code": "evidence_rejected",
                                                   "criterion": cid})
            new_criteria.append(Criterion(cid, text, state, evidence))
        if task is not None:
            task.criteria = new_criteria
        status = str(args.get("status") or "continue")
        reason = str(args.get("reason") or "").strip()
        all_passed = bool(new_criteria) and all(c.state == PASSED for c in new_criteria)
        blocked_any = any(c.state == BLOCKED_CRITERION for c in new_criteria)
        host_status = status
        if status == "complete" and not all_passed:
            host_status = "continue"
        if status == "blocked" or (blocked_any and status != "complete"):
            host_status = "blocked"
        receipt = {
            "ok": True, "accepted": True, "status": host_status, "requested_status": status,
            "criteria": [c.to_dict() for c in new_criteria],
            "rejected": rejected, "reason": reason,
        }
        if rejected:
            receipt["host_note"] = "部分条件因依据不足保留为 pending；请补充可核验回执，不能把文字总结当作通过。"
            receipt["summary"] = "部分验收条件缺少可核验依据"
            self._notice("部分验收条件缺少可核验依据，已保留为待处理。", "evidence_rejected")
        else:
            receipt["summary"] = "已记录目标条件：通过 %d/%d" % (
                sum(1 for c in new_criteria if c.state == PASSED), len(new_criteria))
        self._settle_turn_call(turn, {"call_id": call_id, "name": "update_goal", "args": args}, receipt)
        self._record_tool("update_goal", args, receipt, call_id=call_id, summary="已更新目标进度")
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=False)
        return receipt

    # ------------------------------------------------------------------ interaction handlers

    def _oneshot_available(self):
        if callable(self._oneshot_available_fn):
            try:
                return bool(self._oneshot_available_fn())
            except Exception:
                return False
        try:
            from bandscope.app import agent_oneshot
            status = agent_oneshot.isolation_status()
            return bool(isinstance(status, dict) and status.get("ok"))
        except Exception:
            return False

    def _run_oneshot(self, args):
        runner = self._oneshot_runner
        if runner is None:
            try:
                from bandscope.app import agent_oneshot
                runner = agent_oneshot.run
            except Exception:
                return failure("operation_failed")
        sources = set(self.selected_sources)
        directory = self._directory_path()
        cancelled = lambda: self.closed or self._cancel_event.is_set()
        try:
            result = runner(self.window, args, sources=sources, directory=directory,
                            cancelled=cancelled)
        except TypeError:
            try:
                result = runner(self.window, args, sources=sources, directory=directory)
            except Exception:
                return failure("operation_failed")
        except Exception:
            return failure("operation_failed")
        if not isinstance(result, dict):
            return failure("operation_failed")
        if "ok" not in result:
            result = dict(result, ok=not result.get("error_code"))
        return result

    def _clean_question(self, item):
        out = {
            "id": str(item.get("id")), "prompt": str(item.get("prompt") or ""),
            "context": str(item.get("context") or ""),
            "selection": str(item.get("selection") or "single"),
            "options": [{"id": str(opt.get("id")), "label": str(opt.get("label") or ""),
                         "reason": str(opt.get("reason") or ""),
                         "recommended": bool(opt.get("recommended"))}
                        for opt in (item.get("options") or []) if isinstance(opt, dict)],
            "allow_text": bool(item.get("allow_text")),
        }
        if item.get("unit"):
            out["unit"] = str(item.get("unit"))
        return out

    def _handle_ask_user(self, call_id, args, turn):
        questions = [self._clean_question(q) for q in (args.get("questions") or [])
                     if isinstance(q, dict)]
        path_question = None
        for question in questions:
            option_ids = {opt["id"] for opt in question["options"]}
            if option_ids == set(RESERVED_PATH_OPTIONS):
                path_question = question
                break
        call = {"call_id": call_id, "name": "ask_user", "args": args}
        if path_question is not None:
            oneshot_ok = self._oneshot_available()
            enabled = {"switch_to_authoring": True, "oneshot_code": bool(oneshot_ok),
                       "manual_input": True}
            disabled = {"oneshot_code": "受限数值计算环境当前不可用，不会降级到普通 Python 进程"}
            labels = {
                "switch_to_authoring": ("切到插件制作", "把这次做法做成插件，保留原需求、参数和验收条件继续制作。"),
                "oneshot_code": ("写一次性代码验证并返回结果", "留在处理分析，用受限数值计算得到结果；不创建插件工程或 Skill。"),
                "manual_input": ("自己填写做法", "写下新的做法、简化范围或放弃本步的说明。"),
            }
            options = []
            recommended_used = False
            for opt in path_question["options"]:
                oid = opt["id"]
                label, reason = labels.get(oid, (opt["label"], opt["reason"]))
                recommended = bool(opt.get("recommended")) and not recommended_used and enabled.get(oid, True)
                if recommended:
                    recommended_used = True
                options.append({"id": oid, "label": opt["label"] or label,
                                "reason": opt["reason"] or reason,
                                "recommended": recommended,
                                "enabled": bool(enabled.get(oid, True)),
                                "disabled_reason": "" if enabled.get(oid, True) else disabled.get(oid, "")})
            card_id = "choice-" + uuid.uuid4().hex[:10]
            card = {"kind": "choice", "id": card_id, "status": "open",
                    "prompt": path_question["prompt"] or "现有功能不足以完成这一步，请选择接下来怎么做",
                    "context": path_question["context"] or "",
                    "options": options, "allow_text": True}
            rec = {"card_id": card_id, "card": card, "kind": "path_choice",
                   "questions": [path_question], "call": call, "turn": turn,
                   "enabled": enabled, "disabled": disabled, "status": "open"}
            self._choice_cards[card_id] = rec
            self._open_choice = rec
            self._awaiting = rec
            self._emit_card(card)
            if self.task is not None and self.task.state in ACTIVE_STATES:
                self._transition(WAITING_ANSWER, "等待用户选择路径")
            self._enter_wait()
            if self._goal_card_id:
                self._update_goal_card()
            self._emit_state()
            self._save_session(emit=False)
            return
        card_id = "question-" + uuid.uuid4().hex[:10]
        card = {"kind": "question", "id": card_id, "status": "open", "questions": questions}
        rec = {"card_id": card_id, "card": card, "questions": questions, "call": call,
               "turn": turn}
        self._open_question = rec
        self._awaiting = rec
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_ANSWER, "等待用户回答")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()
        self._save_session(emit=False)

    def _plan_context(self):
        project = self._project_summary()
        pages = {}
        for key, info in self._described_targets.items():
            if isinstance(info, dict) and info.get("revision"):
                pages[key] = info.get("revision")
        return {
            "sources": sorted(self.selected_sources),
            "directory": str(self._directory_path() or ""),
            "chat_only": bool(getattr(self.config, "chat_only", False)),
            "pages": pages,
            "project": {"project_id": project.get("project_id", "") if project else "",
                        "version": project.get("version", "") if project else "",
                        "digest": project.get("digest", "") if project else ""},
        }

    def _handle_present_plan(self, call_id, args, turn):
        # Calls after the plan proposal in the same batch are not executed.
        while self._held_calls:
            cid, name, a = self._held_calls.popleft()
            receipt = failure("not_executed", reason="awaiting_plan", executed=False)
            self._settle_turn_call(turn, {"call_id": cid, "name": name, "args": a}, receipt)
            self._record_tool(name, a, receipt, call_id=cid, summary="未执行（等待计划）")
        if self._open_plan is not None:
            old = self._open_plan
            old_card = dict(old.get("card") or {}, status="superseded")
            old["status"] = "superseded"
            old["card"] = old_card
            self._emit_card(old_card)
            old_call = old.get("call") or {}
            self._settle_turn_call(old.get("turn"), old_call,
                                   failure("not_executed", reason="superseded_by_new_plan", executed=False))
            self._record_tool("present_plan", old_call.get("args", {}),
                              failure("not_executed", reason="superseded_by_new_plan", executed=False),
                              call_id=old_call.get("call_id", ""), summary="已被新版本取代")
            self._leave_wait()
        self._plan_version += 1
        version = self._plan_version
        card_id = "plan-" + uuid.uuid4().hex[:10]
        steps = [{"id": str(s.get("id")), "text": str(s.get("text") or ""),
                  "milestone": bool(s.get("milestone"))}
                 for s in (args.get("steps") or []) if isinstance(s, dict)]
        card = {
            "kind": "plan", "id": card_id, "version": version, "status": "draft",
            "goal": str(args.get("goal") or ""),
            "deliverables": [str(x) for x in (args.get("deliverables") or [])],
            "scope": str(args.get("scope") or ""),
            "excluded": [str(x) for x in (args.get("excluded") or [])],
            "choices": [str(x) for x in (args.get("choices") or [])],
            "assumptions": [str(x) for x in (args.get("assumptions") or [])],
            "steps": steps,
            "changes": [str(x) for x in (args.get("changes") or [])],
            "verification": str(args.get("verification") or ""),
            "actions": ["execute", "revise", "exit", "to_goal"],
        }
        rec = {"card_id": card_id, "card": card, "version": version, "status": "draft",
               "call": {"call_id": call_id, "name": "present_plan", "args": args},
               "turn": turn, "context": self._plan_context(), "reconfirm_digest": None}
        self._open_plan = rec
        self._plan_record = rec
        self._awaiting = rec
        if self.task is not None:
            self.task.goal = str(args.get("goal") or self.task.goal)
            self.task.steps = [dict(step) for step in steps]
            self.task.updated = _now()
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_PLAN, "等待用户确认计划")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        if self.task is not None and self.task.builtin == "plan":
            self._notice("计划 v%d 已生成，等待你确认执行、继续修改或退出。" % version, "plan_ready")
        self._emit_state()
        self._save_session(emit=False)

    # ------------------------------------------------------------------ interrupt intents

    def _before_side_effect(self, name, args):
        if self.task is None or not is_write(name, args) or not isinstance(args, dict):
            return None
        self._intent_seq += 1
        intent = {"kind": "intent", "id": "intent-" + uuid.uuid4().hex[:8], "tool": str(name),
                  "digest": _digest_of(args), "time": _now(), "scope": self._scope_version(),
                  "status": "started"}
        if name in ("export_1d", "export_map"):
            intent["filename"] = str(args.get("filename") or "")
        if name in ("write_project_file", "delete_project_file"):
            intent["project_id"] = str(args.get("project_id") or "")
            intent["path"] = str(args.get("path") or "")
            if name == "write_project_file" and isinstance(args.get("content"), str):
                intent["content_sha256"] = hashlib.sha256(args["content"].encode("utf-8")).hexdigest()
        if name in ("create_result", "run_selection_edc", "manage_view", "operate_control",
                    "commit_result"):
            intent["source_id"] = str(args.get("source_id") or "")
            intent["page_id"] = str(args.get("page_id") or "")
            manager = getattr(self.window, "source_manager", None)
            source = None
            if manager is not None and callable(getattr(manager, "get", None)) and intent["source_id"]:
                try:
                    source = manager.get(intent["source_id"])
                except Exception:
                    source = None
            if source is not None:
                try:
                    intent["before_pages"] = [str(p) for p in list(getattr(source, "page_ids", ()))[:256]]
                except Exception:
                    pass
        self.task.pending.append(intent)
        if len(self.task.pending) > 32:
            # Keep the newest intents but never drop an unverified write marker silently.
            keep = [item for item in self.task.pending
                    if not (isinstance(item, dict) and item.get("kind") == "intent")
                    or item.get("status") == "unverified"]
            intents = [item for item in self.task.pending
                       if isinstance(item, dict) and item.get("kind") == "intent"]
            self.task.pending = keep + intents[-16:]
        self._save_session(emit=False)
        return intent["id"]

    def _clear_intent(self, intent_id, result, name, args):
        if self.task is None or not intent_id:
            return True
        item = next((entry for entry in self.task.pending
                     if isinstance(entry, dict) and entry.get("id") == intent_id), None)
        if item is None:
            return True
        if isinstance(result, dict) and result.get("ok"):
            self.task.pending.remove(item)
            return True
        code = str(result.get("error_code") or "") if isinstance(result, dict) else ""
        executed = result.get("executed") if isinstance(result, dict) else None
        no_side_effect = {"declined", "repeated_operation", "request_conflict", "not_authorized",
                          "not_executed", "invalid_arguments", "file_exists", "invalid_destination",
                          "source_not_found", "stale_target", "revoked", "unsupported_format",
                          "unsupported_page_kind", "no_selections", "invalid_selection", "view_limit",
                          "protected_page", "image_declined", "invalid_value", "stale_source"}
        if code in no_side_effect or executed is False:
            self.task.pending.remove(item)
            return True
        item["status"] = "unverified"
        if code:
            item["error_code"] = code[:64]
        return False

    def _check_intent(self, item):
        tool = str(item.get("tool") or "")
        if tool in ("export_1d", "export_map"):
            filename = str(item.get("filename") or "")
            directory = self._directory_path()
            if filename and directory is not None:
                try:
                    path = directory / filename
                    if path.is_file() and path.stat().st_size > 0:
                        digest = _file_sha256(path)
                        return True, {"tool": tool, "kind": "file", "ref": filename, "digest": digest,
                                      "facts": {"filename": filename, "sha256": digest},
                                      "refs": [filename], "scope": self._scope_version(),
                                      "summary": "核对后复用已写入文件：" + filename}
                except OSError:
                    pass
            return False, ""
        if tool in ("write_project_file", "delete_project_file"):
            pid = str(item.get("project_id") or "")
            path = str(item.get("path") or "")
            host = self._project_host_instance()
            if host is None or not pid or not path:
                return False, ""
            handlers = self._plugin_handlers()
            read = handlers.get("read_project_file") if isinstance(handlers, dict) else None
            if not callable(read):
                return False, ""
            try:
                result = read({"project_id": pid, "path": path})
            except Exception:
                return False, ""
            if tool == "delete_project_file":
                if isinstance(result, dict) and result.get("ok") is False and \
                        result.get("error_code") in ("not_found", "missing", "file_not_found", "no_such_file"):
                    return True, {"tool": tool, "facts": {"deleted": True, "path": path,
                                                          "project_id": pid},
                                  "refs": [path], "scope": self._scope_version(),
                                  "summary": "核对后确认已删除：" + path}
                return False, ""
            if isinstance(result, dict) and result.get("ok"):
                expected = str(item.get("content_sha256") or "")
                digest = str(result.get("digest") or result.get("sha256") or "")
                content = result.get("content")
                content_digest = (hashlib.sha256(content.encode("utf-8")).hexdigest()
                                  if isinstance(content, str) else "")
                if not expected or digest == expected or content_digest == expected:
                    return True, {"tool": tool, "facts": {"project_id": pid, "path": path,
                                                          "digest": digest or expected},
                                  "refs": [path], "scope": self._scope_version(),
                                  "summary": "核对后复用已写入工程文件：" + path}
            return False, ""
        if tool in ("create_result", "run_selection_edc", "manage_view", "operate_control", "commit_result"):
            sid = str(item.get("source_id") or "")
            before = set(str(p) for p in (item.get("before_pages") or []))
            manager = getattr(self.window, "source_manager", None)
            source = None
            if manager is not None and callable(getattr(manager, "get", None)) and sid:
                try:
                    source = manager.get(sid)
                except Exception:
                    source = None
            if source is None or sid not in self.selected_sources:
                return False, ""
            try:
                new = [str(p) for p in getattr(source, "page_ids", ()) if str(p) not in before]
            except Exception:
                new = []
            if new:
                return True, {"tool": tool, "refs": new, "facts": {"new_page_ids": new[:8],
                                                                   "source_id": sid},
                              "scope": self._scope_version(),
                              "summary": "核对后复用已生成页面：" + new[0]}
            return False, ""
        return False, ""

    def _recover_intents(self):
        recovered, unresolved = [], []
        if self.task is None:
            return recovered, unresolved
        for item in list(self.task.pending):
            if not isinstance(item, dict) or item.get("kind") != "intent":
                continue
            ok, evidence = self._check_intent(item)
            if ok:
                self.task.pending.remove(item)
                if evidence:
                    self._add_evidence(evidence)
                    recovered.append(str(evidence.get("summary") or item.get("tool")))
                else:
                    recovered.append(str(item.get("tool")))
            else:
                label = item.get("filename") or item.get("path") or item.get("page_id") or item.get("tool")
                unresolved.append(str(item.get("tool") or "") + "：" + str(label or "") + " 待核对")
        return recovered, unresolved

    # ------------------------------------------------------------------ turn and request engine

    def _segment_elapsed(self):
        if self._segment_started_clock is None:
            return 0.0
        return max(0.0, self._mono() - self._segment_started_clock)

    def _segment_expired(self):
        return self._segment_elapsed() >= SEGMENT_SECONDS - 0.001

    def _turn_safe_for_request(self):
        turn = self._turn
        if turn is None:
            return False
        if turn.pending or getattr(turn, "_outstanding", None):
            return False
        messages = getattr(turn, "messages", None)
        if not isinstance(messages, list) or not messages:
            return False
        last = messages[-1]
        return isinstance(last, dict) and last.get("role") in ("user", "tool")

    def _can_adopt_now(self):
        if self._request is not None or self._held_calls:
            return False
        if self._parked is not None or self._open_question is not None or self._open_plan is not None:
            return False
        if self._waiting_background:
            return False
        if self._turn is not None:
            if self._turn.pending or getattr(self._turn, "_outstanding", None):
                return False
        return True

    def _close_turn(self, stop_code=""):
        turn = self._turn
        if turn is None:
            return
        self._turn = None
        self._need_request = False
        session = self._ensure_session()
        try:
            report = turn.report()
        except Exception:
            report = {}
        try:
            session.tokens = max(0, int(self._turn_base_tokens + getattr(turn, "tokens", 0) or 0))
            session.context_tokens = int(getattr(turn, "used", 0) or 0)
        except Exception:
            pass
        try:
            session.messages = clean_history(turn.messages[1:])
        except Exception:
            pass
        if self.task is not None and isinstance(self.task.usage, dict):
            base = int(self.task.usage.get("token_base", 0) or 0)
            self.task.usage["tokens"] = max(0, int(session.tokens or 0) - base)
        observation = {
            "index": len(session.turns),
            "started": getattr(self, "_turn_started_wall", _now()),
            "ended": _now(),
            "actor": "agent",
            "endpoint_host": str(report.get("endpoint_host") or "")[:120],
            "model": str(report.get("model") or "")[:120],
            "effort": str(report.get("effort") or "")[:16],
            "prompt_fingerprint": str(report.get("prompt_fingerprint") or "")[:64],
            "tool_fingerprint": str(report.get("tool_fingerprint") or "")[:64],
            "context_window": int(report.get("context_window") or 0),
            "steps_limit": int(report.get("steps_limit") or 0),
            "budget": report.get("budget") or None,
            "chat_only": bool(getattr(self.config, "chat_only", False)),
            "grant_mode": self.policy,
            "source_count": len(self.selected_sources),
            "tool_calls": sum(1 for entry in session.entries
                              if isinstance(entry, dict) and entry.get("kind") == "tool"
                              and entry.get("turn") == self._turn_index),
            "tool_failures": sum(1 for entry in session.entries
                                 if isinstance(entry, dict) and entry.get("kind") == "tool"
                                 and entry.get("turn") == self._turn_index
                                 and isinstance(entry.get("result"), dict)
                                 and entry["result"].get("ok") is False),
            "images_approved": 0,
            "stop_code": str(stop_code or "")[:64],
            "recovery_rounds": int(report.get("recovery_rounds") or 0),
            "tokens": int(getattr(turn, "tokens", 0) or 0),
            "context_tokens": int(getattr(turn, "used", 0) or 0),
        }
        if report:
            if isinstance(report.get("requests"), list):
                observation["requests"] = report["requests"]
            if isinstance(report.get("compactions"), list):
                observation["compactions"] = report["compactions"]
            if isinstance(report.get("tools"), list):
                observation["tools"] = [str(name)[:64] for name in report["tools"][:64]]
        session.turns.append(observation)
        if len(session.turns) > 200:
            del session.turns[:-200]
        self._turn_base_tokens = int(session.tokens or 0)

    def _begin_turn(self, prompt_text, reset_segment=False):
        if self.closed or self.task is None:
            return False
        self._turn = None
        self._need_request = False
        if self._grant is None:
            self._grant = self._new_grant(goal=self.task.goal)
        grant = self._grant
        work_mode = self.task.work_mode if self.task.work_mode in ("analysis", "authoring") else "analysis"
        builtin = self.task.builtin if self.task.builtin in ("plan", "goal") else None
        chat_only = bool(getattr(self.config, "chat_only", False))
        try:
            grant.set_context(work_mode, builtin, oneshot=self._oneshot_enabled,
                              plugin_actions=self._plugin_actions(), chat_only=chat_only)
            grant.set_policy(self.policy)
            grant.set_handlers(self._handlers())
        except (ValueError, OSError):
            pass
        tools = grant.available()
        try:
            settings = self._current_settings()
            if settings is None:
                raise Rejected("no_provider")
        except (Rejected, OSError) as exc:
            self._handle_request_error(exc)
            return False
        session = self._ensure_session()
        try:
            from bandscope.agent.prompts import compose
            task_view = self.task.to_dict()
            if isinstance(task_view.get("goal"), str) and len(task_view["goal"]) > 400:
                task_view["goal"] = task_view["goal"][:400] + "…"
            instruction = compose(work_mode, builtin, skills=list(self.task.skills or []),
                                  task=task_view, tool_names=list(tools.keys()),
                                  oneshot=self._oneshot_enabled, chat_only=chat_only,
                                  project=self._project_summary(),
                                  user_messages=self._prompt_user_messages())
        except Exception:
            instruction = None
        history = clean_history(session.messages)
        used = 0
        if isinstance(self.task.usage, dict):
            try:
                used = int(self.task.usage.get("requests", 0) or 0)
            except (TypeError, ValueError):
                used = 0
        steps_limit = getattr(self.config, "steps", 0) or 0
        steps_param = 0
        if isinstance(steps_limit, int) and steps_limit > 0:
            steps_param = max(0, steps_limit - used)
            if steps_param <= 0:
                self._pause_for_limit("step_limit",
                                      "已达到单轮请求额度上限，已保留进度；提高上限后可从断点继续。")
                return False
        budget = 0
        token_limit = getattr(self.config, "session_tokens", 0) or 0
        if isinstance(token_limit, int) and token_limit > 0:
            budget = max(0, token_limit - int(session.tokens or 0))
            if budget <= 0:
                self._pause_for_limit("budget_exceeded",
                                      "已达到本会话 token 用量上限，已保留进度；提高上限后可从断点继续。")
                return False
        if reset_segment or self._segment_started_clock is None:
            self._segment_started_clock = self._mono()
            self._segment_start_task = TaskRecord.from_dict(self.task.to_dict())
            remaining = SEGMENT_SECONDS
            if reset_segment:
                try:
                    self.task.segments = int(self.task.segments or 0) + 1
                except (TypeError, ValueError):
                    self.task.segments = 1
                if isinstance(self.task.usage, dict):
                    self.task.usage["segments"] = self.task.segments
            self._segment_start_task = TaskRecord.from_dict(self.task.to_dict())
        else:
            elapsed = self._segment_elapsed()
            remaining = max(1.0, SEGMENT_SECONDS - elapsed)
        focus = None
        if not chat_only:
            manager = getattr(self.window, "source_manager", None)
            workspace = getattr(self.window, "left_workspace", None)
            active = getattr(manager, "active_id", None) if manager is not None else None
            if active in self.selected_sources:
                page_id = getattr(workspace, "current_page_id", None) if workspace is not None else None
                if page_id:
                    focus = {"source_id": active, "page_id": page_id}
        context_tokens = getattr(self.config, "context_tokens", 1_000_000)
        if not isinstance(context_tokens, int):
            context_tokens = 1_000_000
        effort = getattr(self.config, "effort", self._effort) or self._effort or "max"
        try:
            turn = Turn(settings, tools, prompt_text, effort=effort, focus=focus,
                        history=history, steps=steps_param, seconds=remaining, budget=budget,
                        context=context_tokens,
                        on_compact=lambda count, ok: self._pending_compactions.append((count, ok)),
                        instruction=instruction)
        except (Rejected, OSError, ValueError) as exc:
            self._handle_request_error(exc)
            return False
        self._turn = turn
        self._turn_started_wall = _now()
        self._turn_base_tokens = int(session.tokens or 0)
        self._turn_index = len(session.turns)
        self._recompose_turn = False
        self._need_request = True
        if self._goal_card_id:
            self._update_goal_card()
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._save_session(emit=False)
        return True

    def _limit_reason(self):
        if self.task is None:
            return ""
        usage = self.task.usage if isinstance(self.task.usage, dict) else {}
        steps_limit = getattr(self.config, "steps", 0) or 0
        if isinstance(steps_limit, int) and steps_limit > 0:
            try:
                used = int(usage.get("requests", 0) or 0)
            except (TypeError, ValueError):
                used = 0
            if used >= steps_limit:
                return "已达到单轮请求额度上限（%d 次）" % steps_limit
        token_limit = getattr(self.config, "session_tokens", 0) or 0
        if isinstance(token_limit, int) and token_limit > 0:
            session = self._ensure_session()
            if int(session.tokens or 0) >= token_limit:
                return "已达到本会话 token 用量上限"
        return ""

    def _start_request_worker(self):
        if self._turn is None or self.task is None:
            return
        reason = self._limit_reason()
        if reason:
            self._pause_for_limit("budget_exceeded", reason + "，已保留进度；提高上限后可从断点继续。")
            return
        self._need_request = False
        turn = self._turn
        token = self._task_token
        if isinstance(self.task.usage, dict):
            try:
                self.task.usage["requests"] = int(self.task.usage.get("requests", 0) or 0) + 1
            except (TypeError, ValueError):
                self.task.usage["requests"] = 1
        holder = {}

        def work():
            try:
                if self.transport is not None:
                    holder["response"] = turn.request(transport=self.transport)
                else:
                    holder["response"] = turn.request()
            except BaseException as exc:
                holder["error"] = exc
            finally:
                holder["done"] = True

        self._pending_compactions = []
        thread = threading.Thread(target=work, daemon=True, name="BandScope agent request")
        thread.start()
        self._request = {"token": token, "thread": thread, "holder": holder, "turn": turn,
                         "started": _now()}
        self._save_session(emit=False)

    def _after_usage_update(self, turn):
        session = self._ensure_session()
        try:
            session.tokens = max(0, int(self._turn_base_tokens + getattr(turn, "tokens", 0) or 0))
            session.context_tokens = int(getattr(turn, "used", 0) or 0)
        except Exception:
            pass
        if self.task is not None and isinstance(self.task.usage, dict):
            base = int(self.task.usage.get("token_base", 0) or 0)
            self.task.usage["tokens"] = max(0, int(session.tokens or 0) - base)
        if self._goal_card_id:
            self._update_goal_card()

    def _poll_request(self):
        req = self._request
        if req is None:
            return False
        holder = req["holder"]
        if not holder.get("done"):
            return True
        self._request = None
        if req["token"] != self._task_token or self.closed:
            return True
        if self._pending_compactions:
            compactions = self._pending_compactions
            self._pending_compactions = []
            for count, summarized in compactions:
                if count:
                    self._record_entry({"kind": "notice",
                                        "text": f"已自动压缩较早的 {count} 条对话记录。",
                                        "code": "compacted"}, save=False)
                    self._recompose_turn = True
        if "error" in holder:
            self._handle_request_error(holder["error"])
            return True
        turn = req["turn"]
        if turn is not self._turn:
            return True
        try:
            reply = turn.receive(holder.get("response"))
        except Rejected as exc:
            self._drop_concise_note(turn)
            if self._retry_concise_incomplete(turn, holder.get("response"), exc):
                return True
            self._handle_request_error(exc)
            return True
        except Exception as exc:
            self._drop_concise_note(turn)
            self._handle_request_error(exc)
            return True
        self._drop_concise_note(turn)
        self._after_usage_update(turn)
        if reply is not None:
            self._record_entry({"kind": "assistant", "text": reply}, save=False)
            if self.task is not None and self.task.state == PAUSED:
                self._pending_reply_text = reply
                self._close_turn("paused")
                self._save_session(emit=True)
                return True
            self._after_text_reply(reply, already_recorded=True)
            return True
        calls = turn.hold_batch()
        if self.task is not None and self.task.state == PAUSED:
            self._held_calls = deque(calls)
            self._held_prepared = False
            self._save_session(emit=True)
            return True
        self._accept_batch(calls)
        return True

    def _accept_batch(self, calls):
        calls = list(calls or [])
        if not calls:
            self._held_calls.clear()
            self._held_prepared = True
            return
        ask = next((call for call in calls if call[1] == "ask_user"), None)
        if ask is not None:
            for call in calls:
                if call is ask:
                    continue
                cid, name, args = call
                receipt = failure("not_executed", reason="awaiting_user", executed=False,
                                  next_action="同一批包含需求问题，其他调用未执行；回答后由模型重新生成后续动作。")
                self._settle_turn_call(self._turn, {"call_id": cid, "name": name, "args": args}, receipt)
                self._record_tool(name, args, receipt, call_id=cid, summary="未执行（等待回答）")
            self._held_calls = deque([ask])
        else:
            self._held_calls = deque(calls)
        self._held_prepared = True

    def _prepare_held_batch(self):
        if self._held_prepared:
            return
        calls = list(self._held_calls)
        self._held_calls.clear()
        self._accept_batch(calls)
        self._held_prepared = True

    def _supersede_remaining_held(self, reason):
        turn = self._turn
        while self._held_calls:
            cid, name, args = self._held_calls.popleft()
            receipt = failure("not_executed", reason=str(reason), executed=False)
            if turn is not None:
                self._settle_turn_call(turn, {"call_id": cid, "name": name, "args": args}, receipt)
            self._record_tool(name, args, receipt, call_id=cid, summary="未执行")
        self._held_prepared = True

    def _remove_pending_permission(self, card_id):
        if self.task is None or not isinstance(self.task.usage, dict):
            return
        perms = self.task.usage.get("pending_permissions")
        if isinstance(perms, list) and card_id in perms:
            perms.remove(card_id)
            if not perms:
                self.task.usage.pop("pending_permissions", None)

    def _park_call(self, call_id, name, args, turn, op_class):
        card_id = "perm-" + uuid.uuid4().hex[:10]
        forced = policy.forced(op_class) or name == "commit_result"
        card = self._permission_card_payload(card_id, name, args, status="open", note="", forced=forced)
        record = {"card_id": card_id, "name": name, "args": args, "op_class": op_class,
                  "forced": forced, "status": "open", "call_id": call_id, "turn": turn,
                  "card": card, "started": _now()}
        self._permission_cards[card_id] = record
        self._parked = {"call_id": call_id, "name": name, "args": args,
                        "permission_id": card_id, "turn": turn, "status": "waiting"}
        if self.task is not None and isinstance(self.task.usage, dict):
            perms = self.task.usage.get("pending_permissions")
            if not isinstance(perms, list):
                perms = []
                self.task.usage["pending_permissions"] = perms
            if card_id not in perms:
                perms.append(card_id)
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_PERMISSION, "等待操作许可")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()

    def _background_from_receipt(self, receipt):
        if not isinstance(receipt, dict) or not receipt.get("ok"):
            return None
        active = ("running", "pending", "queued", "background", "submitted", "started")
        task_id = receipt.get("task_id")
        state = str(receipt.get("state") or "").lower()
        if isinstance(task_id, str) and task_id and state in active:
            return {"task_id": task_id, "state": state,
                    "progress": float(receipt.get("progress") or 0.0),
                    "note": str(receipt.get("note") or "")[:200]}
        bg = receipt.get("background")
        if isinstance(bg, dict):
            tid = str(bg.get("task_id") or receipt.get("task_id") or "")
            st = str(bg.get("state") or "").lower()
            if tid and st in active:
                return {"task_id": tid, "state": st,
                        "progress": float(bg.get("progress") or 0.0),
                        "note": str(bg.get("note") or "")[:200]}
        return None

    def _queue_path_failure(self, code, result):
        if self._path_failure_card:
            return
        kept = self._artifact_labels()
        detail = str(result.get("reason") or result.get("detail") or result.get("message")
                     or code)[:300]
        self._path_failure = {"code": code, "detail": detail, "kept": kept}
        retry_enabled = code != "isolation_unavailable"
        retry_reason = ("受限计算环境不可用，不会降级为普通 Python 进程" if not retry_enabled
                        else "修正参数或失败原因后再次运行受限数值计算。")
        options = [
            {"id": "retry", "label": "修正后重试", "reason": retry_reason,
             "recommended": retry_enabled, "enabled": retry_enabled,
             "disabled_reason": "" if retry_enabled else retry_reason},
            {"id": "switch_to_authoring", "label": "切到插件制作",
             "reason": "把这次做法做成插件，保留原需求、参数与验收条件。",
             "recommended": False, "enabled": True, "disabled_reason": ""},
            {"id": "manual_input", "label": "自己填写做法",
             "reason": "写下新的做法、简化范围或放弃本步的说明。",
             "recommended": not retry_enabled, "enabled": True, "disabled_reason": ""},
        ]
        context = ("失败原因：" + str(code) + "（" + detail + "）；已保留：" +
                   ("、".join(kept[:6]) if kept else "无") +
                   "。可选：修正后重试、切到插件制作，或在下方填写新的做法。")
        card_id = "path-fail-" + uuid.uuid4().hex[:10]
        card = {"kind": "choice", "id": card_id, "status": "open",
                "prompt": "所选一次性计算路径失败，请选择下一步",
                "context": context, "options": options, "allow_text": True}
        rec = {"card_id": card_id, "card": card, "kind": "path_failure", "status": "open",
               "enabled": {item["id"]: item["enabled"] for item in options},
               "disabled": {item["id"]: item["disabled_reason"] for item in options}}
        self._choice_cards[card_id] = rec
        self._path_failure_card = card_id
        self._emit_card(card)

    def _finish_path_failure_state(self):
        if not self._path_failure_card:
            return
        self._supersede_remaining_held("path_failed")
        self._close_turn("path_failed")
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_ANSWER, "路径失败，等待用户选择")
        self._enter_wait()
        self._emit_state()
        self._save_session(emit=False)

    def _project_match_label(self, match):
        pid = str(match.get("project_id") or match.get("id") or "")
        return str(match.get("name") or pid), pid

    def _project_match_reason(self, match):
        pid = str(match.get("project_id") or match.get("id") or "")
        modified = match.get("modified_at", match.get("modified"))
        when = ""
        if isinstance(modified, (int, float)) and not isinstance(modified, bool):
            try:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(modified)))
            except (OverflowError, OSError, ValueError):
                when = ""
        installed_version = str(match.get("installed_version") or "")
        installed = bool(match.get("installed")) or bool(installed_version)
        install_text = (("已安装 v" + installed_version) if installed_version
                        else ("已安装" if installed else "未安装"))
        parts = ["工程 ID：" + pid, "最后修改：" + (when or "未知"), "安装状态：" + install_text]
        version = str(match.get("version") or "")
        if version:
            parts.append("版本：v" + version)
        return "；".join(parts)

    def _open_project_choice(self, call_id, args, turn, result):
        matches = [item for item in (result.get("matches") or []) if isinstance(item, dict)]
        options = []
        for match in matches:
            name, pid = self._project_match_label(match)
            if not pid:
                continue
            options.append({"id": pid, "label": name + "（" + pid + "）",
                            "reason": self._project_match_reason(match),
                            "recommended": False, "enabled": True, "disabled_reason": ""})
        card_id = "choice-" + uuid.uuid4().hex[:10]
        card = {"kind": "choice", "id": card_id, "status": "open",
                "prompt": "找到多个匹配的插件工程，请选择要绑定的工程",
                "context": "共找到 %d 个匹配；请根据名称、工程 ID、最后修改时间和安装状态选择。" % len(options),
                "options": options, "allow_text": False}
        entry = self._record_tool("find_project", args, result, call_id=call_id,
                                  summary="找到多个匹配，等待用户选择")
        rec = {"card_id": card_id, "card": card, "kind": "project_choice", "status": "open",
               "call": {"call_id": call_id, "name": "find_project", "args": args},
               "turn": turn, "matches": matches, "result": result, "tool_entry": entry}
        self._choice_cards[card_id] = rec
        self._open_choice = rec
        self._awaiting = rec
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_ANSWER, "等待选择插件工程")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()
        self._save_session(emit=False)

    def _find_project_choice_receipt(self, chosen, rec):
        pid = str(chosen.get("project_id") or chosen.get("id") or "")
        name = str(chosen.get("name") or pid)
        summary = {key: chosen.get(key) for key in
                   ("project_id", "id", "name", "version", "description", "modified_at", "modified",
                    "digest", "complete", "installed", "installed_version", "error")
                   if key in chosen}
        original = rec.get("result") or {}
        return {
            "ok": True, "status": "found", "selected": pid, "project_id": pid,
            "project": summary, "matches": list(rec.get("matches") or []),
            "count": len(rec.get("matches") or []),
            "query": original.get("query", ""),
            "message": "用户已选择：" + name + "（" + pid + "）",
            "summary": "已绑定插件工程：" + name + "（" + pid + "）",
        }

    def _answer_project_choice(self, rec, option, text):
        cid = str(rec.get("card_id"))
        if text and not option:
            self._notice("请从列表中选择一个匹配的插件工程。", "invalid_answer")
            return False
        matches = [item for item in (rec.get("matches") or []) if isinstance(item, dict)]
        by_id = {}
        for match in matches:
            pid = str(match.get("project_id") or match.get("id") or "")
            if pid:
                by_id[pid] = match
        chosen = by_id.get(str(option or ""))
        if chosen is None or text:
            self._notice("请从列表中选择一个匹配的插件工程。", "invalid_answer")
            return False
        pid = str(chosen.get("project_id") or chosen.get("id") or "")
        if not self.set_project(pid, validate=False):
            self._notice("无法绑定所选插件工程，请核对工程是否仍在制作目录中。", "project_missing")
            return False
        name, _ = self._project_match_label(chosen)
        card = dict(rec.get("card") or {}, status="resolved",
                    choice={"option": pid, "text": ""})
        label = name + "（" + pid + "）"
        card["context"] = str(card.get("context") or "") + "\n已选择：" + label
        rec["card"] = card
        self._emit_card(card)
        receipt = self._find_project_choice_receipt(chosen, rec)
        call = rec.get("call") or {}
        turn = rec.get("turn")
        self._choice_cards.pop(cid, None)
        self._open_choice = None
        self._awaiting = None
        self._leave_wait()
        self._settle_turn_call(turn, call, receipt)
        self._record_tool("find_project", call.get("args", {}), receipt,
                          call_id=call.get("call_id", ""), summary="已选择插件工程")
        self._record_result("find_project", call.get("args", {}), receipt)
        self._notice("已绑定插件工程：" + label, "project_bound")
        if self.task is not None:
            if self.task.state == WAITING_ANSWER:
                self._transition(RUNNING, "已选择插件工程")
            elif self.task.state == PAUSED:
                self._paused_from = RUNNING
        self._save_session(emit=True)
        return True

    def _execute_tool_call(self, call_id, name, args, turn, *, live_token=None):
        if self._grant is None:
            receipt = failure("revoked", executed=False)
            self._settle_turn_call(turn, {"call_id": call_id, "name": name, "args": args}, receipt)
            self._record_tool(name, args, receipt, call_id=call_id, summary="未执行")
            return receipt
        intent_id = None
        try:
            intent_id = self._before_side_effect(name, args)
        except Exception:
            intent_id = None
        self._live_token = ({"name": name, "consumed": False, "card_id": live_token}
                            if live_token else None)
        started = _now()
        try:
            result = self._grant.call(name, args)
        except Exception:
            result = failure("operation_failed")
        finally:
            self._live_token = None
        duration = _now() - started
        if not isinstance(result, dict):
            result = failure("operation_failed")
        cleared = True
        try:
            cleared = self._clear_intent(intent_id, result, name, args)
        except Exception:
            cleared = True
        if name == "find_project" and isinstance(result, dict) and result.get("ok"):
            status = str(result.get("status") or "")
            matches = [item for item in (result.get("matches") or []) if isinstance(item, dict)]
            if status == "found":
                chosen_id = str(result.get("selected") or "")
                chosen = next((item for item in matches
                               if str(item.get("project_id") or item.get("id") or "") == chosen_id), None)
                if chosen is None and matches:
                    chosen = matches[0]
                    chosen_id = str(chosen.get("project_id") or chosen.get("id") or chosen_id)
                if chosen_id and self.set_project(chosen_id, validate=False):
                    result = dict(result, selected=chosen_id,
                                  project=dict(chosen) if chosen else result.get("project"))
                    name_text = str((chosen or {}).get("name") or chosen_id)
                    self._notice("已按名称找到并绑定插件工程：" + name_text + "（" + chosen_id + "）",
                                 "project_bound")
            elif status == "ambiguous" and len(matches) > 1:
                self._open_project_choice(call_id, args, turn, result)
                return result
        self._settle_turn_call(turn, {"call_id": call_id, "name": name, "args": args}, result)
        summary = self._tool_summary(name, result)
        self._record_tool(name, args, result, call_id=call_id, duration=duration, summary=summary)
        if isinstance(args, dict) and args.get("project_id") and self.task is not None \
                and self.task.work_mode == "authoring":
            pid = str(args["project_id"])
            created = (name == "write_project_file" and isinstance(result, dict)
                       and result.get("ok") and result.get("created") is True)
            if created:
                if self.set_project(pid, validate=False):
                    self._notice("已绑定新建插件工程：" + pid, "project_bound")
            elif isinstance(result, dict) and result.get("ok") and not self.project_id:
                self.project_id = pid
                if self.session is not None:
                    self.session.project_id = pid
                self._notice("已绑定插件工程：" + pid, "project_bound")
        try:
            self._record_result(name, args, result)
        except Exception:
            pass
        if name == "describe_page" and isinstance(result, dict) and result.get("ok"):
            sid = str((args or {}).get("source_id") or result.get("source_id") or "")
            pid = str((args or {}).get("page_id") or result.get("page_id") or "")
            if sid and pid:
                self._described_targets[sid + ":" + pid] = {
                    "revision": result.get("revision"),
                    "selection_ids": result.get("selection_ids") or [],
                    "frame_indices": result.get("frame_indices") or [],
                }
        if isinstance(args, dict) and args.get("project_id") and self.task is not None \
                and self.task.work_mode == "authoring":
            try:
                self._update_plugin_card(str(args["project_id"]), receipt=result, args={"tool": name})
            except Exception:
                pass
        bg = self._background_from_receipt(result)
        if bg:
            if not isinstance(self.task.background, dict):
                self.task.background = {}
            self.task.background[bg["task_id"]] = dict(
                bg, status={"task_id": bg["task_id"], "state": bg["state"],
                            "progress": bg.get("progress", 0.0), "note": bg.get("note", "")})
            self._waiting_background = bg["task_id"]
        if name == "run_oneshot_code" and isinstance(result, dict) and not result.get("ok"):
            code = str(result.get("error_code") or "")
            if code not in ("declined", "revoked", "cancelled", "not_executed",
                            "not_authorized", "repeated_operation"):
                self._queue_path_failure(code, result)
        declined = isinstance(result, dict) and result.get("error_code") == "declined"
        unverified = (not cleared) and intent_id is not None
        if self._goal_card_id:
            self._update_goal_card()
        if self._path_failure_card:
            self._finish_path_failure_state()
        elif declined:
            self._supersede_remaining_held("declined")
            self._finish_declined()
        elif unverified and self.task is not None and self.task.state not in FINAL_STATES:
            self._supersede_remaining_held("write_unknown")
            self._close_turn("write_unknown")
            self._paused_from = RUNNING
            self._resume_prompt = "写入结果未知，请先核对相关页面或文件；核对成功会复用，否则重做缺失部分。"
            if self.task.state in ACTIVE_STATES:
                self._transition(PAUSED, "写入结果未知，已暂停等待核对")
            self._notice("无法确认写入结果，已标记为待核对并暂停任务；请核对工作区或导出目录。",
                         "write_unknown")
        self._save_session(emit=False)
        return result

    def _execute_next_held(self):
        if not self._held_prepared:
            self._prepare_held_batch()
        if not self._held_calls:
            return
        call_id, name, args = self._held_calls.popleft()
        turn = self._turn
        if turn is None:
            return
        if not isinstance(args, dict):
            args = {}
        if name == "ask_user":
            self._handle_ask_user(call_id, args, turn)
            return
        if name == "present_plan":
            self._handle_present_plan(call_id, args, turn)
            return
        if name == "update_goal":
            self._handle_update_goal(call_id, args, turn)
            return
        if name == "propose_skill":
            self._propose_skill_receipt(call_id, args, turn)
            return
        op_class = policy.classify(name, args)
        need = False
        if self._grant is not None:
            try:
                need = self._grant.confirmation_needed(name, args)
            except Exception:
                need = False
        if need:
            self._park_call(call_id, name, args, turn, op_class)
            return
        self._execute_tool_call(call_id, name, args, turn)

    def _finish_declined(self):
        self._close_turn("declined")
        if self.task is not None and self.task.state not in FINAL_STATES:
            self._transition(STOPPED, "用户拒绝操作")
        if self._goal_card_id:
            self._update_goal_card()
        self._release_grant()
        self._memory = None
        self.builtin = None
        self._notice("你已拒绝该操作，任务已停止。", "declined")
        self._save_session(emit=True)

    def _finish_task_done(self, reason):
        self._close_turn("done")
        task = self.task
        if task is None:
            return
        if task.state not in FINAL_STATES:
            self._transition(DONE, reason)
        task.pending = [item for item in task.pending
                        if not (isinstance(item, dict) and item.get("kind") == "intent")]
        if self._plan_record and self._plan_record.get("status") == "executing":
            card = dict(self._plan_record.get("card") or {}, status="done")
            self._plan_record["card"] = card
            self._plan_record["status"] = "done"
            self._emit_card(card)
        if self._goal_card_id:
            self._update_goal_card()
        self._release_grant(end_turn=True)
        self._memory = None
        self.builtin = None
        if self.session is not None:
            self.session.work_mode = self.work_mode
        self._save_session(emit=True)

    def _finish_plan_missing(self):
        self._close_turn("plan_missing")
        task = self.task
        if task is not None and task.state not in FINAL_STATES:
            self._transition(STOPPED, "计划模式下未提交计划卡")
        self._release_grant()
        self._memory = None
        self.builtin = None
        if self.session is not None:
            self.session.work_mode = self.work_mode
        self._notice("计划模式下模型未提交计划卡，本轮已结束且未执行任何操作；你的回答已保留，"
                     "可以继续要求制定计划。", "plan_missing")
        self._save_session(emit=True)

    def _segment_progress(self):
        if self._segment_start_task is None or self.task is None:
            return False
        try:
            return bool(is_progress(self._segment_start_task, self.task))
        except Exception:
            return False

    def _pause_for_limit(self, code, reason):
        self._close_turn(code)
        self._paused_from = RUNNING
        self._resume_prompt = "请从断点继续未完成的任务，不要重复已完成的步骤。"
        if self.task is not None and self.task.state not in FINAL_STATES:
            self._transition(PAUSED, reason)
        if self._goal_card_id:
            self._update_goal_card()
        self._notice(reason + " 可提高上限后点击继续，从断点接着做。", code)
        self._save_session(emit=True)

    def _pause_goal(self, reasons):
        self._close_turn("goal_paused")
        self._paused_from = RUNNING
        self._resume_prompt = ("请从断点继续未完成的目标，不要重复已完成的步骤；"
                               "只有全部验收条件都有可核验依据时才可完成。")
        reason = "目标尚未完成，已暂停：" + "；".join(str(item) for item in reasons if item)
        if self.task is not None and self.task.state not in FINAL_STATES:
            self._transition(PAUSED, reason)
        if self._goal_card_id:
            self._update_goal_card()
        self._notice(reason, "goal_paused")
        self._save_session(emit=True)

    def _evaluate_goal_reply(self, text):
        task = self.task
        if task is None:
            return
        if self._waiting_background and self._background_running():
            self._close_turn("background_wait")
            if task.state in ACTIVE_STATES:
                self._transition(WAITING_BACKGROUND, "等待后台计算")
            self._save_session(emit=True)
            return
        criteria = self._criteria()
        current_items = self._current_evidence()
        unmet = []
        downgraded = []
        for criterion in criteria:
            if criterion.state == PASSED:
                if not self._evidence_supported(criterion.evidence, current_items):
                    criterion.state = PENDING
                    criterion.evidence = ""
                    downgraded.append(criterion.id)
                    unmet.append(criterion)
            else:
                unmet.append(criterion)
        if downgraded:
            self._notice("部分验收条件缺少可核验依据，已保留为待处理：" +
                         "、".join(downgraded[:6]), "evidence_rejected")
            self._record_error("update_goal", {"error_code": "evidence_rejected",
                                               "criteria": downgraded[:8]})
        if criteria and not unmet:
            self._finish_task_done("全部验收条件通过")
            return
        reasons = []
        if not criteria:
            reasons.append("还没有可核验的验收条件")
        blocked = [c for c in criteria if c.state == BLOCKED_CRITERION]
        if blocked:
            reasons.append("存在受阻条件：" + "、".join(c.text[:40] for c in blocked[:4]))
        failed = [c for c in criteria if c.state == "failed"]
        if failed:
            reasons.append("存在失败条件：" + "、".join(c.text[:40] for c in failed[:4]))
        limit_reason = self._limit_reason()
        if limit_reason:
            reasons.append(limit_reason)
        usage = task.usage if isinstance(task.usage, dict) else {}
        try:
            corrections = int(usage.get("corrections", 0) or 0)
        except (TypeError, ValueError):
            corrections = 0
        if corrections >= 5:
            reasons.append("纠错次数已达上限")
        if not self._segment_progress():
            reasons.append("本段没有新的可核验进展")
        if reasons:
            pending_labels = "、".join(c.id + "：" + c.text[:40] for c in unmet[:6])
            if pending_labels:
                reasons.append("尚未满足：" + pending_labels)
            self._pause_goal(reasons)
            return
        self._close_turn("segment_continue")
        pending_labels = "；".join(c.id + "：" + c.text[:80] for c in unmet[:8])
        self._pending_turn_prompt = (
            "继续完成同一目标。上一段已有新的可核验进展。尚未满足的条件：" +
            (pending_labels or "请核对全部条件的依据") +
            "。请从断点继续，不要重复已完成步骤；只有全部条件都有可核验依据时才可完成。")
        self._pending_turn_reset_segment = True
        self._notice("本段已有新进展，已在同一目标下自动接续。", "segment_continue")
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()
        self._save_session(emit=True)

    def _after_text_reply(self, text, already_recorded=False):
        if self.task is None:
            return
        if self.task.state in FINAL_STATES:
            return
        if self._queued_appends and self._can_adopt_now():
            self._close_turn("reply")
            self._adopt_appends()
            return
        if self.task.builtin == "goal":
            self._evaluate_goal_reply(text)
            return
        if self.task.builtin == "plan":
            self._close_turn("plan_reply")
            if self._plan_record and str(self._plan_record.get("status")) == "draft":
                if self.task.state in ACTIVE_STATES:
                    self._transition(WAITING_PLAN, "等待用户确认计划")
                self._notice("计划说明已更新；请在当前计划卡上选择执行、继续修改或退出。", "plan_wait")
                self._save_session(emit=True)
                return
            if self._plan_record is None:
                if not self._plan_no_card_retry:
                    self._plan_no_card_retry = True
                    self._pending_turn_prompt = (
                        "刚才的回复没有提交计划卡。计划模式必须先调用 present_plan 提交可编辑计划卡"
                        "（目标、范围、步骤与验证方式）；纯文字说明或只读结论不能代替计划卡，也不会被视为完成。"
                        "请现在调用 present_plan 提交计划；若信息不足，请在计划中列出假设或待确认选择。")
                    self._pending_turn_reset_segment = False
                    self._save_session(emit=True)
                    return
                self._finish_plan_missing()
                return
            self._finish_task_done("已回复")
            return
        if self._waiting_background and self._background_running():
            self._close_turn("background_wait")
            if self.task.state in ACTIVE_STATES:
                self._transition(WAITING_BACKGROUND, "等待后台计算")
            self._save_session(emit=True)
            return
        self._finish_task_done("完成")

    def _drop_concise_note(self, turn):
        if turn is None:
            return
        note = getattr(turn, "_concise_note_message", None)
        if note is None:
            return
        turn._concise_note_message = None
        try:
            if note in turn.messages:
                turn.messages.remove(note)
        except Exception:
            pass

    def _retry_concise_incomplete(self, turn, response, exc):
        """Retry a length-truncated reply once with a short be-concise note."""
        if turn is None or getattr(exc, "code", "") != "incomplete_response":
            return False
        if getattr(turn, "_concise_retried", False):
            return False
        try:
            choice = (response or {}).get("choices", [None])[0] or {}
            finish = str(choice.get("finish_reason") or "")
        except Exception:
            finish = ""
        if finish != "length":
            return False  # Content-filter truncation pauses instead of retrying.
        task = self.task
        if task is None or task.state in FINAL_STATES or task.state == PAUSED:
            return False
        if turn is not self._turn:
            return False
        turn._concise_retried = True
        note = {"role": "user", "content": CONCISE_RETRY_NOTE}
        turn.messages.append(note)
        turn._concise_note_message = note
        self._need_request = True
        return True

    def _handle_request_error(self, exc):
        self._request = None
        self._drop_concise_note(self._turn)
        code = str(getattr(exc, "code", "") or "")
        if isinstance(exc, TimeoutError) and not code:
            code = "timeout"
        if isinstance(exc, OSError) and not code:
            code = "io_error"
        if not code:
            code = "operation_failed"
        if self.task is None:
            return
        if self.task.state == PAUSED:
            self._close_turn(code)
            self._resume_prompt = self._resume_prompt or "请核对模型设置或稍后继续未完成的任务，不要重复已完成步骤。"
            self._notice("模型请求未完成（" + code + "），进度已保留。", code[:64])
            self._save_session(emit=True)
            return
        if code == "budget_exceeded":
            limit = self._limit_reason()
            if limit:
                self._pause_for_limit("budget_exceeded", limit + "，已保留进度；提高上限后可从断点继续。")
            else:
                self._handle_segment_timeout()
            return
        if code == "step_limit":
            self._pause_for_limit("step_limit",
                                  "已达到单轮请求额度上限，已保留进度；提高上限后可从断点继续。")
            return
        if code == "recovery_limit":
            self._close_turn(code)
            self._paused_from = RUNNING
            self._resume_prompt = "请核对目标、参数或更换方法后再继续，避免重复同一失败。"
            if self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "自动纠错已达上限，已暂停并保留进度")
            if self._goal_card_id:
                self._update_goal_card()
            self._notice("自动纠错已达上限，已暂停并保留进度。", "recovery_limit")
            self._save_session(emit=True)
            return
        if code == "context_exceeded":
            self._close_turn(code)
            self._paused_from = RUNNING
            self._resume_prompt = "对话上下文过长，请调整上下文长度或缩小范围后继续。"
            if self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "对话已超出设置的上下文长度")
            if self._goal_card_id:
                self._update_goal_card()
            self._notice("对话已超出设置的上下文长度，已暂停并保留进度。", "context_exceeded")
            self._save_session(emit=True)
            return
        if code == "declined":
            self._finish_declined()
            return
        if code in ("revoked", "not_authorized"):
            self._close_turn(code)
            self._paused_from = RUNNING
            self._resume_prompt = "授权已变化或撤销，请重新核对数据源、目录与授权后继续。"
            if self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "授权已失效，已暂停")
            if self._goal_card_id:
                self._update_goal_card()
            self._notice("授权已变化或撤销，任务已暂停；请核对数据源、目录与授权后继续。", code)
            self._save_session(emit=True)
            return
        texts = {
            "timeout": "模型请求超时，已保留进度",
            "empty_reply": "模型没有返回内容，已保留进度",
            "incomplete_response": "回复被截断或被内容过滤，已保留进度",
            "unknown_tool": "模型请求了当前模式不允许的工具，已保留进度",
            "unexpected_tools": "模型返回了意外的工具调用，已保留进度",
            "unpaired_calls": "工具调用编号缺失或重复，已保留进度",
            "no_provider": "还没有配置模型服务",
            "missing_key": "请填写 API 密钥",
            "profile_changed": "已保存的模型配置发生变化",
            "invalid_service": "模型服务地址或模型名不合法",
            "invalid_limits": "上限设置不合法",
            "image_declined": "未发送图片",
            "HTTP 401": "模型服务拒绝了密钥",
            "HTTP 402": "请检查模型服务账户余额",
            "HTTP 429": "模型服务请求过于频繁",
            "stale_target": "确认期间页面或选区发生变化，已拒绝该操作，请核对页面后继续",
        }
        message = texts.get(code)
        if not message:
            if code.startswith("HTTP"):
                message = "模型服务返回错误（" + code + "）"
            elif isinstance(exc, TimeoutError):
                message = "模型请求超时"
            else:
                message = "模型请求未完成（" + code + "）"
        self._close_turn(code)
        self._paused_from = RUNNING
        self._resume_prompt = "请从断点继续未完成的任务，不要重复已完成的步骤。"
        if self.task.state not in FINAL_STATES:
            self._transition(PAUSED, message)
        if self._goal_card_id:
            self._update_goal_card()
        self._notice(message + "，已保留进度；请检查设置或稍后点击继续。", code[:64])
        self._save_session(emit=True)

    def _handle_segment_timeout(self):
        task = self.task
        if task is None:
            return
        turn = self._turn
        if turn is not None:
            while self._held_calls:
                cid, name, args = self._held_calls.popleft()
                receipt = failure("not_executed", reason="time_limit", executed=False)
                self._settle_turn_call(turn, {"call_id": cid, "name": name, "args": args}, receipt)
                self._record_tool(name, args, receipt, call_id=cid, summary="未执行（单段时限）")
            if self._parked:
                parked = self._parked
                rec = self._permission_cards.get(parked.get("permission_id"))
                if rec and rec.get("status") == "open":
                    self._mark_permission(rec["card_id"], "superseded", "单段时限")
                receipt = failure("not_executed", reason="time_limit", executed=False)
                self._settle_turn_call(turn, {"call_id": parked["call_id"], "name": parked["name"],
                                              "args": parked["args"]}, receipt)
                self._record_tool(parked["name"], parked["args"], receipt,
                                  call_id=parked["call_id"], summary="未执行（单段时限）")
                self._remove_pending_permission(parked.get("permission_id"))
                self._parked = None
            self._held_prepared = True
        self._close_turn("time_limit")
        progress = self._segment_progress()
        if task.builtin == "goal":
            limit_reason = self._limit_reason()
            usage = task.usage if isinstance(task.usage, dict) else {}
            try:
                corrections = int(usage.get("corrections", 0) or 0)
            except (TypeError, ValueError):
                corrections = 0
            if progress and not limit_reason and corrections < 5:
                pending = "；".join(c.id + "：" + c.text[:80] for c in self._criteria()
                                   if c.state != PASSED)
                self._pending_turn_prompt = (
                    "继续完成同一目标。上一段已到 5 分钟执行时限且已有新的可核验进展。" +
                    ("尚未满足的条件：" + pending + "。" if pending else "请核对全部条件的依据。") +
                    "请从断点继续，不要重复已完成步骤。")
                self._pending_turn_reset_segment = True
                self._notice("本段已到 5 分钟执行时限，已有新的可核验进展，已在同一目标下自动接续。",
                             "segment_continue")
                if self._goal_card_id:
                    self._update_goal_card()
                self._emit_state()
                self._save_session(emit=True)
                return
            reasons = ["已到单段 5 分钟执行时限"]
            if limit_reason:
                reasons.append(limit_reason)
            if corrections >= 5:
                reasons.append("纠错次数已达上限")
            if not progress:
                reasons.append("本段没有新的可核验进展")
            self._pause_goal(reasons)
            return
        kept = self._artifact_labels()
        notice = "已达到单段 5 分钟执行时限，已保留进度"
        if kept:
            notice += "：" + "、".join(kept[:8])
        notice += "。可点击继续从断点接着做。"
        self._paused_from = RUNNING
        self._resume_prompt = "请从断点继续未完成的任务，不要重复已完成的步骤。"
        if task.state not in FINAL_STATES:
            self._transition(PAUSED, "达到单段执行时限")
        if self._goal_card_id:
            self._update_goal_card()
        self._notice(notice, "budget_exceeded")
        self._save_session(emit=True)

    def _supersede_plan_for_revision(self):
        rec = self._open_plan
        if not rec:
            return
        card = dict(rec.get("card") or {}, status="superseded")
        rec["status"] = "superseded"
        rec["card"] = card
        self._emit_card(card)
        call = rec.get("call") or {}
        receipt = {"ok": True, "plan_id": card.get("id"), "version": rec.get("version"),
                   "decision": "revise", "summary": "用户要求修改计划"}
        self._open_plan = None
        self._awaiting = None
        self._plan_record = None
        self._leave_wait()
        self._settle_turn_call(rec.get("turn"), call, receipt)
        self._record_tool("present_plan", call.get("args", {}), receipt,
                          call_id=call.get("call_id", ""), summary="用户要求修改计划")
        self._close_turn("plan_revise")

    def _adopt_appends(self):
        if not self._queued_appends:
            return
        items = self._queued_appends
        self._queued_appends = []
        if self.task is None or self.task.state in FINAL_STATES:
            return
        texts = []
        session = self._ensure_session()
        for item in items:
            text_value = str(item.get("text") or "")
            if text_value:
                texts.append(text_value)
            entry = item.get("entry")
            if isinstance(entry, dict):
                updated = dict(entry)
                updated["pending"] = False
                updated["adopted"] = True
                for stored in session.entries:
                    if isinstance(stored, dict) and stored.get("id") == entry.get("id") \
                            and stored.get("kind") == "user":
                        stored.pop("pending", None)
                        stored["adopted"] = True
                        break
                self._emit({"type": "entry", "entry": updated})
        text = "\n".join(texts).strip()
        if not text:
            return
        if self._turn is not None:
            self._close_turn("append")
        if not isinstance(self.task.constraints, list):
            self.task.constraints = []
        if text not in self.task.constraints:
            self.task.constraints.append(text)
        self._bump_scope()
        self.task.updated = _now()
        if self.task.state in (WAITING_PLAN, WAITING_ANSWER, WAITING_PERMISSION):
            try:
                self._transition(RUNNING, "采纳补充指令")
            except Exception:
                pass
        if self.task.state not in ACTIVE_STATES:
            try:
                self._transition(RUNNING, "采纳补充指令")
            except Exception:
                pass
        self._pending_turn_prompt = text
        self._pending_turn_reset_segment = False
        self._segment_start_task = TaskRecord.from_dict(self.task.to_dict())
        self._notice("已采纳补充指令，范围与验收条件已更新；已完成内容保留，未开始的旧操作已作废。",
                     "append_adopted")
        self._save_session(emit=True)

    # ------------------------------------------------------------------ background tasks

    def _background_running(self):
        task_id = self._waiting_background
        if not task_id:
            return False
        if self._grant is not None:
            try:
                status = self._grant.tasks.query(task_id)
            except Exception:
                status = None
            if isinstance(status, dict):
                return str(status.get("state") or "").lower() in (
                    "running", "pending", "queued", "background", "submitted", "started")
        if self.task is not None and isinstance(self.task.background, dict):
            info = self.task.background.get(task_id)
            if isinstance(info, dict):
                state = str(info.get("state") or "").lower()
                if state in ("running", "pending", "queued", "background", "submitted", "started"):
                    return True
        return False

    def _poll_background(self):
        task_id = self._waiting_background
        if not task_id or self.task is None:
            return False
        status = None
        if self._grant is not None:
            try:
                status = self._grant.tasks.query(task_id)
            except Exception:
                status = None
            if status is None:
                results = getattr(self._grant, "task_results", None)
                if isinstance(results, dict) and task_id in results and results[task_id] is not None:
                    status = {"task_id": task_id, "state": "succeeded", "progress": 1.0,
                              "result": results[task_id]}
        if status is None:
            if isinstance(self.task.background, dict):
                info = self.task.background.get(task_id)
                if isinstance(info, dict) and isinstance(info.get("status"), dict):
                    status = info["status"]
        if not isinstance(status, dict):
            return False
        state = str(status.get("state") or "").lower()
        terminal = state in ("succeeded", "failed", "cancelled", "canceled", "timed_out",
                             "timeout", "stopped", "done", "completed")
        background = self.task.background if isinstance(self.task.background, dict) else {}
        previous = background.get(task_id)
        new_info = dict(previous) if isinstance(previous, dict) else {"task_id": task_id}
        for key in ("state", "progress", "note", "error_code"):
            if key in status:
                new_info[key] = status[key]
        new_info["task_id"] = task_id
        new_info["status"] = status
        background[task_id] = new_info
        self.task.background = background
        if not terminal:
            if previous != new_info:
                if self._goal_card_id:
                    self._update_goal_card()
                self._save_session(emit=False)
            return True
        self._waiting_background = None
        if self._background_wait_since is not None:
            elapsed_clock = max(0.0, self._mono() - self._background_wait_since[0])
            elapsed_mono = max(0.0, self._mono_real() - self._background_wait_since[1])
            self._background_wait_since = None
            if self._segment_started_clock is not None:
                self._segment_started_clock += elapsed_clock
            if self._turn is not None and elapsed_mono:
                try:
                    self._turn.shift(elapsed_mono)
                except Rejected:
                    pass
        result = status.get("result")
        if state in ("succeeded", "done", "completed"):
            facts = {"task_id": task_id, "state": state}
            if isinstance(result, (str, int, float)) and not isinstance(result, bool):
                facts["result"] = result
            elif result is not None:
                facts["result_digest"] = _digest_of(result)
            self._add_evidence({"tool": "background", "ref": task_id, "facts": facts,
                                "refs": [task_id], "scope": self._scope_version(),
                                "summary": "后台任务完成：" + str(task_id)[:24]})
        else:
            self._record_error("background", {"task_id": task_id, "state": state,
                                              "error_code": str(status.get("error_code") or state)})
        summary = "后台任务 " + str(task_id) + " 已结束（状态：" + state + "）"
        if state in ("succeeded", "done", "completed"):
            summary += "，结果已保留。"
        else:
            summary += "，错误：" + str(status.get("error_code") or state) + "。"
        self._notice(summary, "background_done")
        task = self.task
        if task.state == PAUSED:
            self._paused_from = RUNNING
            self._resume_prompt = summary + " 请核对结果并继续当前任务。"
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
            return True
        if task.state == WAITING_BACKGROUND:
            try:
                self._transition(RUNNING, "后台计算结束")
            except Exception:
                pass
        if self._turn is not None:
            self._close_turn("background")
        self._pending_turn_prompt = summary + " 请核对结果并继续当前任务。"
        self._pending_turn_reset_segment = False
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        return True

    def _ensure_goal_card(self, create=False, goal=""):
        if self.task is None:
            return
        if self._goal_card_id and isinstance(self._cards.get(self._goal_card_id), dict):
            self._update_goal_card()
            return
        self._goal_card_id = "goal-" + self.task.id[:10]
        card = {"kind": "goal", "id": self._goal_card_id, "status": "running",
                "goal": str(goal or self.task.goal or ""),
                "criteria": [c.to_dict() for c in self._criteria()],
                "current_step": "", "waiting": "model",
                "usage": self._task_usage_summary(), "artifacts": self._goal_artifacts(),
                "segments": int(self.task.segments or 0)}
        self._cards[self._goal_card_id] = card
        self._emit_card(card)

    def _task_usage_summary(self):
        if self.task is None:
            return {}
        usage = self.task.usage if isinstance(self.task.usage, dict) else {}
        return {"tokens": int(usage.get("tokens", 0) or 0) if not isinstance(usage.get("tokens"), bool) else 0,
                "requests": int(usage.get("requests", 0) or 0) if not isinstance(usage.get("requests"), bool) else 0,
                "segments": int(self.task.segments or 0),
                "steps": len(self.task.evidence)}

    def _goal_artifacts(self):
        items = []
        seen = set()
        if self.task is None:
            return items

        def add(kind, ref, label):
            ref = str(ref or "")
            if not ref:
                return
            key = (kind, ref)
            if key in seen:
                return
            seen.add(key)
            items.append({"kind": str(kind), "ref": ref, "label": str(label or ref)})

        for ev in self.task.evidence:
            if not isinstance(ev, dict):
                continue
            if ev.get("kind") == "file" and ev.get("ref"):
                add("file", ev["ref"], ev["ref"])
            for ref in ev.get("refs") or []:
                if not isinstance(ref, str) or not ref:
                    continue
                if "." in ref and any(ref.lower().endswith(ext) for ext in (".csv", ".pdf", ".npz")):
                    add("file", ref, ref)
                elif ref.startswith("plugin:") or ref == self.project_id:
                    add("plugin", ref, (self._project_summary() or {}).get("name") or ref)
                else:
                    add("result", ref, ref)
        if self.project_id:
            add("plugin", self.project_id, (self._project_summary() or {}).get("name") or self.project_id)
        return items[:16]

    def _artifact_labels(self):
        labels = []
        for item in self._goal_artifacts():
            label = str(item.get("label") or item.get("ref") or "")
            if label and label not in labels:
                labels.append(label)
        return labels

    def _update_goal_card(self):
        if self.task is None or not self._goal_card_id:
            return
        card = self._cards.get(self._goal_card_id)
        if not isinstance(card, dict):
            return
        state = self.task.state
        status = "running"
        if state == DONE:
            status = "done"
        elif state == STOPPED:
            status = "stopped"
        elif state == PAUSED:
            status = "paused"
        elif state == BLOCKED_CRITERION:
            status = "blocked"
        waiting = ""
        if state in (WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN):
            waiting = "user"
        elif state == WAITING_BACKGROUND or self._waiting_background:
            waiting = "background"
        elif state == RUNNING and (self._request is not None or self._need_request
                                   or self._turn is not None):
            waiting = "model"
        current_step = ""
        if self.task.steps:
            last = self.task.steps[-1]
            current_step = str(last.get("text") if isinstance(last, dict) else last)[:120]
        new_card = {
            "kind": "goal", "id": self._goal_card_id, "status": status,
            "goal": str(self.task.goal or card.get("goal") or ""),
            "criteria": [c.to_dict() for c in self._criteria()],
            "current_step": current_step, "waiting": waiting,
            "usage": self._task_usage_summary(),
            "artifacts": self._goal_artifacts(),
            "segments": int(self.task.segments or 0),
        }
        if new_card == card:
            return
        self._cards[self._goal_card_id] = new_card
        self._emit_card(new_card)

    # ------------------------------------------------------------------ restart continuation

    def _verify_restore(self, task):
        diffs = []
        seen_diff = set()

        def add(text):
            if text and text not in seen_diff:
                seen_diff.add(text)
                diffs.append(text)

        session = self._ensure_session()
        expected = {}
        targets = set()
        exports = []
        for entry in session.entries:
            if not isinstance(entry, dict) or entry.get("kind") != "tool":
                continue
            if entry.get("origin", "agent") != "agent":
                continue
            result = entry.get("result")
            args = entry.get("args")
            if not isinstance(result, dict) or not isinstance(args, dict) or result.get("ok") is False:
                continue
            sid = str(args.get("source_id") or result.get("source_id") or "")
            pid = str(args.get("page_id") or result.get("page_id") or "")
            if entry.get("name") == "describe_page" and sid and pid:
                expected[(sid, pid)] = result
            if sid and pid:
                targets.add((sid, pid))
            rid = str(result.get("result_page_id") or "")
            if rid and sid:
                targets.add((sid, rid))
            if entry.get("name") in ("export_1d", "export_map") and isinstance(result.get("filename"), str):
                exports.append(result["filename"])
        file_items = []
        for ev in task.evidence:
            if isinstance(ev, dict) and ev.get("kind") == "file" and isinstance(ev.get("ref"), str):
                file_items.append(ev)
        if not file_items and exports:
            for filename in dict.fromkeys(exports):
                file_items.append({"ref": filename, "digest": ""})
        for sid in sorted({sid for sid, _pid in targets}):
            if sid not in self.selected_sources:
                add("数据源未重新授权：" + sid[:8])
        manager = getattr(self.window, "source_manager", None)
        grant = self._grant
        for (sid, pid), result in list(expected.items()):
            if sid not in self.selected_sources:
                continue
            source = None
            if manager is not None and callable(getattr(manager, "get", None)):
                try:
                    source = manager.get(sid)
                except Exception:
                    source = None
            if source is None:
                add("数据源不存在或已关闭：" + sid[:8])
                continue
            if manager is not None and callable(getattr(manager, "is_closing", None)):
                try:
                    if manager.is_closing(sid):
                        add("数据源已关闭：" + sid[:8])
                        continue
                except Exception:
                    pass
            if pid not in getattr(source, "page_ids", ()):
                add("页面不存在：" + pid[:12])
                continue
            if grant is None:
                continue
            try:
                current = grant.call("describe_page", {"source_id": sid, "page_id": pid})
            except Exception:
                current = {"ok": False, "error_code": "operation_failed"}
            if not current.get("ok"):
                add("页面无法核对：" + pid[:12] + "（" + str(current.get("error_code") or "error") + "）")
                continue
            if current.get("revision") != result.get("revision"):
                old_sel = result.get("selection_ids")
                if isinstance(old_sel, list) and old_sel != current.get("selection_ids"):
                    add("选区已变化：" + pid[:12])
                old_frames = result.get("frame_indices")
                if isinstance(old_frames, list) and old_frames != current.get("frame_indices"):
                    add("扫描帧已变化：" + pid[:12])
                add("页面内容已变化：" + pid[:12])
        for sid, pid in targets:
            if (sid, pid) in expected or sid not in self.selected_sources:
                continue
            source = None
            if manager is not None and callable(getattr(manager, "get", None)):
                try:
                    source = manager.get(sid)
                except Exception:
                    source = None
            if source is None:
                add("数据源不存在或已关闭：" + sid[:8])
                continue
            if pid not in getattr(source, "page_ids", ()):
                add("页面不存在：" + pid[:12])
        directory = self._directory_path()
        if file_items and directory is None:
            add("导出目录未重新授权")
        elif directory is not None:
            for ev in file_items:
                name = str(ev.get("ref") or "")
                if not name:
                    continue
                path = directory / name
                try:
                    if not path.is_file():
                        add("导出文件缺失：" + name)
                        continue
                    expected_digest = str(ev.get("digest") or "")
                    if expected_digest and _file_sha256(path) != expected_digest:
                        add("导出文件内容已变化：" + name)
                except OSError:
                    add("导出文件无法读取：" + name)
        project_id = str(getattr(session, "project_id", "") or "")
        if project_id:
            host = self._project_host_instance()
            data = None
            if host is not None and callable(getattr(host, "card_data", None)):
                try:
                    data = host.card_data(project_id)
                except Exception:
                    data = None
            if host is None:
                add("插件工程服务不可用，无法核对工程：" + project_id)
            elif not isinstance(data, dict) or not data:
                add("绑定工程不存在：" + project_id)
            else:
                usage = task.usage if isinstance(task.usage, dict) else {}
                stored_digest = str(usage.get("project_digest") or "")
                stored_version = str(usage.get("project_version") or "")
                digest = ""
                for key in ("digest", "content_digest", "revision"):
                    if data.get(key):
                        digest = str(data[key])
                        break
                current_version = str(data.get("version") or "")
                if stored_digest and digest and stored_digest != digest:
                    add("工程内容已变化：" + project_id)
                elif stored_version and current_version and stored_version != current_version:
                    add("工程版本已变化：" + project_id)
        summary_text = "已核对页面 %d 个、文件 %d 个" % (len(expected), len(file_items))
        if project_id:
            summary_text += "、工程 " + project_id
        return diffs, summary_text

    def restore_continue(self):
        if self.closed:
            return False
        if not self._restorable_pending:
            if self.task is not None and self.task.state == PAUSED:
                return self.resume()
            return False
        task = self.task
        if task is None:
            return False
        self._sync_external_config()
        self._reset_runtime_only_keep_task()
        self._restore_plugin_cards(emit=True)
        task = self.task
        self._memory = TaskMemory()
        self._grant = self._new_grant(goal=task.goal)
        self._oneshot_enabled = bool(task.usage.get("oneshot")) if isinstance(task.usage, dict) else False
        self.work_mode = task.work_mode if task.work_mode in ("analysis", "authoring") else "analysis"
        self.builtin = task.builtin if task.builtin in ("plan", "goal") else None
        session = self._ensure_session()
        session.work_mode = self.work_mode
        if self._grant is not None:
            self._grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                                    plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
            self._grant.set_handlers(self._handlers())
        recovered_intents, unresolved_intents = self._recover_intents()
        if recovered_intents:
            self._notice("已核对并复用中断前写入的结果：" + "；".join(recovered_intents[:4]),
                         "intent_recovered")
        diffs, summary = self._verify_restore(task)
        for item in unresolved_intents:
            label = "写入结果待核对：" + item
            if label not in diffs:
                diffs.append(label)
        if diffs:
            self._restore_differences = diffs
            self._restorable_pending = True
            if task.state != PAUSED:
                task.state = PAUSED
            task.reason = "继续任务前需要核对差异"
            card_id = "restore-" + task.id[:10]
            existing = self._restore_choice_cards.get(card_id)
            if existing and existing.get("status") == "open":
                card = existing["card"]
            else:
                card = {
                    "kind": "choice", "id": card_id, "status": "open",
                    "prompt": "继续任务前需要核对差异",
                    "context": "；".join(diffs[:10]),
                    "options": [
                        {"id": "rebind", "label": "重新选择数据源或导出目录",
                         "reason": "重新取得授权后再次核对，不沿用旧授权。",
                         "recommended": True, "enabled": True, "disabled_reason": ""},
                        {"id": "redo_missing", "label": "只重做缺失或变化的部分",
                         "reason": "保留仍然有效的产物，只重做有差异的部分。",
                         "recommended": False, "enabled": True, "disabled_reason": ""},
                        {"id": "end", "label": "结束任务", "reason": "结束这个未完成任务，保留已有产物。",
                         "recommended": False, "enabled": True, "disabled_reason": ""},
                    ],
                    "allow_text": True,
                }
                self._restore_choice_cards[card_id] = {"card_id": card_id, "card": card,
                                                       "status": "open"}
            self._emit_card(card)
            self._notice("核对发现差异：" + "；".join(diffs[:8]), "restore_diff")
            self._save_session(emit=True)
            return True
        self._start_restored_task([], redo=False)
        return True

    def _reset_runtime_only_keep_task(self):
        # Drop runtime state while retaining the pending task record and session entries.
        self._task_token += 1
        self._release_grant()
        self._memory = None
        self._turn = None
        self._turn_index = len(self._ensure_session().turns)
        self._turn_base_tokens = int(self._ensure_session().tokens or 0)
        self._request = None
        self._need_request = False
        self._segment_started_clock = None
        self._segment_start_task = None
        self._wait_started = None
        self._paused_from = None
        self._paused_at = None
        self._queued_appends = []
        self._held_calls.clear()
        self._held_prepared = True
        self._parked = None
        self._awaiting = None
        self._open_question = None
        self._open_plan = None
        self._open_choice = None
        self._plan_record = None
        self._question_supplement = {}
        self._pending_permission = None
        self._permission_cards = {}
        self._choice_cards = {}
        self._plugin_records = {}
        self._cards = {}
        self._waiting_background = None
        self._background_wait_since = None
        self._pending_reply_text = None
        self._resume_prompt = None
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._plan_no_card_retry = False
        self._pending_compactions = []
        self._recompose_turn = False
        self._path_failure = None
        self._path_failure_card = None
        self._described_targets = {}
        self._restore_choice_cards = {}
        self._restore_differences = []
        self._cancel_event = threading.Event()
        self._intent_seq = 0
        self._goal_card_id = None

    def _start_restored_task(self, differences, redo=False, instruction=""):
        task = self.task
        if task is None:
            return False
        self._restorable_pending = False
        for card_id, rec in list(self._restore_choice_cards.items()):
            if rec.get("status") == "open":
                card = dict(rec["card"], status="resolved")
                rec["card"] = card
                rec["status"] = "resolved"
                self._emit_card(card)
        self._restore_choice_cards = {}
        if self._grant is None:
            self._memory = TaskMemory()
            self._grant = self._new_grant(goal=task.goal)
        if self._grant is not None:
            self._grant.set_context(self.work_mode, self.builtin, oneshot=self._oneshot_enabled,
                                    plugin_actions=self._plugin_actions(),
                                    chat_only=bool(getattr(self.config, "chat_only", False)))
            self._grant.set_handlers(self._handlers())
        self._paused_from = None
        self._paused_at = None
        self._wait_started = None
        self._turn = None
        self._request = None
        self._need_request = False
        self._held_calls.clear()
        self._held_prepared = True
        self._parked = None
        self._open_question = None
        self._open_plan = None
        self._open_choice = None
        self._awaiting = None
        self._plan_record = None
        self._queued_appends = []
        self._pending_reply_text = None
        self._resume_prompt = None
        if isinstance(task.pending, list):
            task.pending = [item for item in task.pending
                            if not (isinstance(item, dict) and item.get("kind") == "intent")]
        if self.builtin == "goal":
            self._ensure_goal_card(create=True, goal=task.goal)
        if task.state in FINAL_STATES:
            return False
        if task.state != RUNNING:
            self._transition(RUNNING, "继续未完成的任务")
        prompt = ("继续上次未完成的任务。目标：" + str(task.goal or "") +
                  "。宿主已重新取得数据源与目录授权，并核对了版本、选区及帧、已写文件和工程摘要。")
        if differences:
            prompt += ("核对差异：" + "；".join(str(item) for item in differences[:10]) +
                       "。只重做缺失或变化的部分，保留并复用仍然有效的结果，不要重复已完成的步骤。")
        else:
            prompt += "核对未发现差异，请从断点继续，不要重复已完成的步骤。"
        prompt += " 重启不会复用临时数组、图片引用、旧授权和未决批准；旧批准只作为历史记录。"
        if instruction:
            prompt += " 用户补充：" + str(instruction)
        self._pending_turn_prompt = prompt
        self._pending_turn_reset_segment = True
        self._restore_differences = []
        self._notice("已重新核对授权与版本，继续未完成任务。", "restore_continue")
        self._save_session(emit=True)
        return True

    def restore_end(self):
        if self.closed:
            return False
        task = self.task
        if task is None:
            self._restorable_pending = False
            self._emit_state()
            return False
        for card_id, rec in list(self._restore_choice_cards.items()):
            if rec.get("status") == "open":
                card = dict(rec["card"], status="resolved")
                rec["card"] = card
                rec["status"] = "resolved"
                self._emit_card(card)
        self._restore_choice_cards = {}
        self._restore_differences = []
        self._restorable_pending = False
        if task.state not in FINAL_STATES:
            self._transition(STOPPED, "用户结束未完成任务")
        if self._goal_card_id:
            self._update_goal_card()
        self._release_grant()
        self._memory = None
        self.builtin = None
        self._notice("已结束上次未完成的任务，已有产物会保留。", "restore_end")
        self._save_session(emit=True)
        return True

    # ------------------------------------------------------------------ MCP pairing

    def pair_mcp(self, client=""):
        self._sync_external_config()
        client_name = str(client or "")
        grant = AgentSession(
            self.window, set(self.selected_sources), self._directory_path(), mode=self.policy,
            confirm=self._mcp_confirm_callback,
            approve_image=(lambda png, page, name=client_name:
                           self._mcp_approve_image(png, page, client=name)),
            show_preview=self._show_preview_callback, goal="")
        grant.mcp_client = client_name
        grant.lock_to_analysis()
        grant.set_context("analysis", None, oneshot=False,
                          plugin_actions=self._plugin_actions(),
                          chat_only=bool(getattr(self.config, "chat_only", False)))
        grant.set_handlers(self._project_handlers())
        grant.on_reported = self._record_mcp_entry
        self._mcp_sessions.append(grant)
        return grant

    mcp_grant = pair_mcp

    def _record_mcp_entry(self, name, args, data, client=""):
        entry = None
        dialog = getattr(self.window, "agent_dialog", None)
        current = getattr(dialog, "current", None) if dialog is not None else None
        entries = getattr(current, "entries", None) if current is not None else None
        if isinstance(entries, list) and entries:
            last = entries[-1]
            if isinstance(last, dict) and last.get("kind") == "tool" and \
                    last.get("name") == name and last.get("origin") == "mcp":
                entry = dict(last)
        if entry is None:
            entry = tool_entry(name, args, data, "", "mcp", _now(), client=client)
        session = self._ensure_session()
        if current is not None and getattr(current, "id", None) == session.id:
            existing = {(e.get("kind"), e.get("time"), e.get("name"))
                        for e in session.entries if isinstance(e, dict)}
            if (entry.get("kind"), entry.get("time"), entry.get("name")) not in existing:
                session.entries.append(entry)
        else:
            session.entries.append(entry)
        self._save_session(emit=False)

    def _mcp_confirm_callback(self, name, args):
        dialog = getattr(self.window, "agent_dialog", None)
        approve = getattr(dialog, "_approve_mcp", None) if dialog is not None else None
        if callable(approve):
            try:
                return bool(approve(name, args))
            except Exception:
                pass
        if callable(self.confirm):
            return self._sync_confirm_hook(name, args, policy.classify(name, args))
        return False

    def _mcp_approve_image(self, png, page, client=""):
        page = page if isinstance(page, dict) else {}
        name = str(page.get("tool") or "observe_plot")
        dialog = getattr(self.window, "agent_dialog", None)
        approve = getattr(dialog, "_approve_mcp", None) if dialog is not None else None
        if callable(approve):
            recipient = (f"外部 MCP（自报名称 {client}，可能转发给其他服务）" if client else "")
            try:
                return bool(approve(name, page, png=png, recipient=recipient))
            except Exception:
                pass
        if callable(self.approve_image):
            try:
                return bool(self.approve_image(png, page))
            except Exception:
                return False
        if callable(self.confirm):
            return self._sync_confirm_hook(name, page, policy.SENSITIVE)
        return False

    def select_project(self, project_id):
        return self.set_project(project_id)

    # ------------------------------------------------------------------ tick

    def tick(self):
        if self.closed:
            return
        try:
            self._sync_external_config()
        except Exception:
            pass
        if self._restorable_pending:
            return
        if self._request is not None:
            self._poll_request()
            return
        task = self.task
        if task is None:
            return
        if task.state == PAUSED:
            if self._waiting_background:
                self._poll_background()
            return
        if task.state in FINAL_STATES:
            return
        # Resolve a parked permission request first.
        if self._parked is not None:
            parked = self._parked
            rec = self._permission_cards.get(parked.get("permission_id"))
            status = parked.get("status")
            if rec is not None:
                if rec.get("status") in ("approved", "auto", "declined", "superseded"):
                    status = rec.get("status")
            if status in ("waiting", "open", None):
                if self._queued_appends:
                    self._supersede_parked("superseded_by_user")
                    status = "superseded"
                else:
                    return
            if status in ("approved", "auto"):
                self._parked = None
                self._remove_pending_permission(parked.get("permission_id"))
                self._leave_wait()
                if task.state == WAITING_PERMISSION:
                    self._transition(RUNNING, "继续已批准的操作")
                self._execute_tool_call(parked["call_id"], parked["name"], parked["args"],
                                        parked["turn"], live_token=parked.get("permission_id"))
                return
            if status == "declined":
                self._parked = None
                self._remove_pending_permission(parked.get("permission_id"))
                self._leave_wait()
                receipt = failure("declined", executed=False)
                self._settle_turn_call(parked.get("turn"),
                                       {"call_id": parked["call_id"], "name": parked["name"],
                                        "args": parked["args"]}, receipt)
                self._record_tool(parked["name"], parked["args"], receipt,
                                  call_id=parked["call_id"], summary="已拒绝")
                self._supersede_remaining_held("declined")
                self._finish_declined()
                return
            # superseded
            self._parked = None
            self._remove_pending_permission(parked.get("permission_id"))
            self._leave_wait()
            reason = str(parked.get("reason", "superseded"))
            receipt = failure("not_executed", reason=reason, executed=False)
            self._settle_turn_call(parked.get("turn"),
                                   {"call_id": parked["call_id"], "name": parked["name"],
                                    "args": parked["args"]}, receipt)
            self._record_tool(parked["name"], parked["args"], receipt,
                              call_id=parked["call_id"], summary="未执行（已被取代）")
            if reason == "superseded_by_user":
                if task.state == WAITING_PERMISSION:
                    self._transition(RUNNING, "该操作未执行")
                self._save_session(emit=False)
                return
            self._close_turn("grant_changed")
            self._paused_from = RUNNING
            self._resume_prompt = "授权范围已变化，之前依赖旧授权的步骤已作废；请核对后从断点继续。"
            if task.state in ACTIVE_STATES or task.state == WAITING_PERMISSION:
                self._transition(PAUSED, "授权已变化，已暂停等待核对")
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
            return
        # Appending while a plan card waits supersedes the old plan and starts a revision.
        if self._queued_appends and task.state == WAITING_PLAN and self._open_plan is not None:
            self._supersede_plan_for_revision()
            self._adopt_appends()
            return
        # Append while a question/choice waits is handled by send as a supplement; otherwise adopt.
        if self._queued_appends and self._can_adopt_now() and task.state == RUNNING:
            self._adopt_appends()
            return
        # Background polling.
        if self._waiting_background and not self._held_calls:
            if task.state == RUNNING and self._turn is not None and self._turn_safe_for_request():
                self._close_turn("background_wait")
            if task.state in ACTIVE_STATES and task.state != WAITING_BACKGROUND:
                if self._background_wait_since is None:
                    self._background_wait_since = (self._mono(), self._mono_real())
                self._transition(WAITING_BACKGROUND, "等待后台计算")
                if self._goal_card_id:
                    self._update_goal_card()
                self._save_session(emit=True)
            if self._poll_background():
                return
            return
        # Held tool calls from the current batch.
        if self._held_calls:
            if task.state in (WAITING_ANSWER, WAITING_PLAN, WAITING_PERMISSION,
                              WAITING_BACKGROUND):
                return
            if self._queued_appends:
                self._supersede_remaining_held("superseded_by_user")
                self._close_turn("append")
                self._adopt_appends()
                return
            if self._segment_expired():
                self._handle_segment_timeout()
                return
            self._execute_next_held()
            return
        if task.state in (WAITING_ANSWER, WAITING_PLAN, WAITING_PERMISSION):
            return
        if self._path_failure_card:
            return
        if self._waiting_background:
            if task.state != WAITING_BACKGROUND:
                if self._turn is not None:
                    self._close_turn("background_wait")
                if task.state in ACTIVE_STATES:
                    self._transition(WAITING_BACKGROUND, "等待后台计算")
                    self._save_session(emit=True)
            if self._poll_background():
                return
            return
        if task.state == WAITING_BACKGROUND:
            if self._poll_background():
                return
            return
        if self._recompose_turn and task.state == RUNNING and self._turn is not None \
                and self._turn_safe_for_request():
            self._recompose_turn = False
            self._close_turn("compacted")
            self._pending_turn_prompt = ("上下文已压缩。请结合系统提示中的当前任务状态摘要与验收条件"
                                         "继续未完成步骤，不要遗漏已确认条件或重复已完成步骤。")
            self._pending_turn_reset_segment = False
            self._save_session(emit=False)
            return
        if self._pending_turn_prompt is not None and self._turn is None:
            if task.state not in ACTIVE_STATES:
                return
            prompt = self._pending_turn_prompt
            reset = self._pending_turn_reset_segment
            self._pending_turn_prompt = None
            self._pending_turn_reset_segment = False
            self._begin_turn(prompt, reset_segment=reset)
            return
        if self._turn is None:
            return
        if task.state != RUNNING:
            return
        if self._need_request or self._turn_safe_for_request():
            if self._segment_expired():
                self._handle_segment_timeout()
                return
            self._start_request_worker()
            return
