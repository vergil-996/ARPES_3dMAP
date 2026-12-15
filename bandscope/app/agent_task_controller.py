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
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import replace
from pathlib import Path

from bandscope.agent import policy
from bandscope.agent.intent import (
    INTENT_AMBIGUOUS, INTENT_CANCEL_STEP, INTENT_NONE, INTENT_PAUSE, INTENT_RESUME,
    INTENT_STOP, IntentContext, IntentDecision, blank_view_request, classify, has_affirmative,
    has_consent, is_negative_reply, looks_like_cancel_command,
)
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
from bandscope.app.agent_conflicts import (
    ACTION_ALLOW, ACTION_ASK, ACTION_FORK, ACTION_FORK_DRAFT, ACTION_PAUSE_ASK, ACTION_RENAME,
    EFFECT_DATA, EFFECT_DISPLAY, EFFECT_EXPORT, EFFECT_PLUGIN_PROJECT, EFFECT_PLUGIN_TRIAL,
    REASON_DATA_DIFFERENT_PARAMS, REASON_DATA_SAME_PARAMS, REASON_DISPLAY_CHANGED_SINCE_SEEN,
    REASON_DISPLAY_SAME_VALUE, REASON_PLUGIN_TRIAL_CONFLICT, REASON_SESSION_CLOSED,
    REASON_TASK_STOPPED, ConflictCoordinator, Decision,
)
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import (
    AgentSession, DEFERRED_TIMEOUTS, DEFERRED_TOOLS, DeferredCall, DeferredStage, PAGE_TOOLS,
    display_digest, result_pages,
)
from bandscope.app.agent_target import (
    CURRENT_MISSING_MESSAGE, CURRENT_NOT_ALLOWED_MESSAGE, TARGET_NONE, TARGET_OK,
    TARGET_UNCONFIRMED, TaskBinding, build_binding, change_question, current_display,
    display_page_request, invalid_reason, lost_notice, make_target, mismatch_message,
    normalize_target, page_title, source_pages, target_label, target_status,
)

SEGMENT_SECONDS = None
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
_VIEW_ACTIONS_CHANGING = frozenset({"new", "open", "activate", "switch_source", "zoom", "unzoom"})
_VIEW_CONFIRM_DECLINED_NEXT = "用户暂不切换画面；请说明需要用户手动切换，或改用不需要切换的做法。"
_VIEW_CONFIRM_DECLINED_MESSAGE = "用户暂不切换画面。"
_VIEW_CONFIRM_NEGATIVE_TERMS = (
    "先不切", "不切", "别切", "不用切", "不要切", "先不", "暂时不", "先别", "不需要", "不必",
    "不要", "不用", "算了", "不看了", "不看", "不打开", "不换", "不改", "不去了", "不行",
    "不可以", "不好",
)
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
_HEX_PAGE_ID = re.compile(r"^[0-9a-fA-F]{32}$")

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


def _view_confirm_negative(text):
    """Refusal of a proposed view switch; the shared rule also covers 不能 / 不想 / 不是."""
    if is_negative_reply(text):
        return True
    compact = re.sub(r"[\s，,。．.！!？?、；;：:～~…·—\-‐'\"“”‘’「」『』（）()\[\]【】<>《》]+", "", str(text or "").lower())
    if not compact:
        return False
    if compact in ("不", "不了", "否", "不用了", "不要了", "不切了", "先不切", "算了"):
        return True
    return any(term in compact for term in _VIEW_CONFIRM_NEGATIVE_TERMS)


class TaskController:
    """Owns one window's foreground Agent task, its grant, cards and persistence."""

    def __init__(self, window, config, *, store=None, listener=None, clock=None, transport=None,
                 managed=False):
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
        self._pending_intent_directives = []
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._view_confirm_pending = False
        self._view_confirm = None
        self._view_switch_consented = False
        self._target = None
        self._binding = None
        self._pending_binding_revision = None
        self._result_pages = []
        self._background_tokens = {}
        self._in_flight_step = None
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
        # Session / task / batch identity (stage 3A) and the 3B job-runner hook.
        self.managed = bool(managed)
        self.bound_session_id = None
        self.jobs = None
        self._deferred = None
        self._deferred_ids = []
        self.deferred_timeouts = dict(DEFERRED_TIMEOUTS)
        self._idle_task_id = "idle-" + uuid.uuid4().hex[:12]
        self._run_nonce = uuid.uuid4().hex[:8]
        self._batch_seq = 0
        self._batch_id = ""
        self._card_meta = {}
        # Window-level conflict coordination (stage 4A): shared coordinator is injected by
        # AgentSessionHost; a standalone controller creates its own on first use.
        self.conflicts = None
        self._conflict_owned = False
        self._conflict_task_key = None
        self._conflict_hold = None
        self._conflict_wait = None
        self._conflict_override = None
        self._conflict_active_call_id = ""
        self._conflict_call_meta = {}
        self._viewed = True
        self._new_batch()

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

    def _task_identifier(self):
        task = self.task
        return str(getattr(task, "id", "") or self._idle_task_id)

    def _new_batch(self):
        self._batch_seq += 1
        self._batch_id = "%s:%d:%d:%s" % (self._task_identifier(), self._task_token,
                                          self._batch_seq, self._run_nonce)
        return self._batch_id

    def _scope_identifiers(self):
        session = self.session
        sid = self.bound_session_id or (getattr(session, "id", "") if session is not None else "")
        return {"session_id": str(sid or ""), "task_id": self._task_identifier(),
                "batch_id": self._batch_id or ""}

    def scope_ids(self):
        """Current session/task/batch identifiers (also used by 3B background jobs)."""
        return self._scope_identifiers()

    def _emit(self, event):
        if self.closed or not isinstance(event, dict):
            return
        listener = self.listener
        if callable(listener):
            out = dict(event)
            scope = self._scope_identifiers()
            out["session_id"] = scope["session_id"]
            out["task_id"] = scope["task_id"]
            out["batch_id"] = scope["batch_id"]
            listener(out)

    def _notice(self, text, code="", detail=None, *, result_page_id=None, result_title=None):
        text = str(text)
        code = str(code or "")[:64]
        entry = {"kind": "notice", "text": text, "code": code, "time": _now(),
                 "turn": self._turn_index}
        event = {"type": "notice", "text": text, "code": code}
        if detail:
            entry["detail"] = str(detail)
            event["detail"] = str(detail)
        if result_page_id:
            entry["result_page_id"] = str(result_page_id)[:128]
            event["result_page_id"] = entry["result_page_id"]
        if result_title:
            entry["result_title"] = str(result_title)[:300]
            event["result_title"] = entry["result_title"]
        session = self._ensure_session()
        session.entries.append(entry)
        self._emit({"type": "entry", "entry": entry})
        self._emit(event)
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
            self._target = None
            self.work_mode = self.session.work_mode if self.session.work_mode in ("analysis", "authoring") else "analysis"
            self.builtin = None
            self.skills = []
            self.project_id = getattr(self.session, "project_id", "") or ""
        if not self.bound_session_id:
            self.bound_session_id = self.session.id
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
            "target": self._target_snapshot(),
            "target_pages": self._target_pages_snapshot(),
            "current_target": self._current_target_snapshot(),
        }
        return snap

    def _target_pages_snapshot(self):
        try:
            return source_pages(self.window, self.selected_sources)
        except Exception:
            return []

    def _current_target_snapshot(self):
        try:
            display = current_display(self.window)
        except Exception:
            display = None
        if not display:
            return None
        result = dict(display)
        result["allowed"] = display.get("source_id") in self.selected_sources
        return result

    # ------------------------------------------------------------------ processing target

    def _target_snapshot(self):
        target = normalize_target(self._target) if self._target is not None else None
        if target is None:
            return {"status": TARGET_NONE, "source_id": "", "page_id": "", "page_title": "",
                    "sample_alias": "", "data_scope_id": None, "pinned_at": 0.0}
        try:
            status, reason = target_status(self.window, self.selected_sources, target)
        except Exception:
            status, reason = TARGET_UNCONFIRMED, "unavailable"
        data = dict(target)
        data["status"] = status
        data["reason"] = reason
        if status == TARGET_OK:
            live = make_target(self.window, target["source_id"], target["page_id"])
            if live:
                data["page_title"] = live.get("page_title") or data.get("page_title", "")
                data["sample_alias"] = live.get("sample_alias") or data.get("sample_alias", "")
                data["data_scope_id"] = live.get("data_scope_id", data.get("data_scope_id"))
        return data

    def _store_target(self, target):
        normalized = normalize_target(target)
        if normalized is None:
            return None
        self._target = normalized
        session = self._ensure_session()
        session.target = normalized
        return normalized

    def _apply_target_change(self, target):
        task = self.task
        running = (task is not None and task.state not in FINAL_STATES
                   and not self._restorable_pending)
        old_binding = self._binding
        normalized = self._store_target(target)
        if normalized is None:
            return False
        if isinstance(getattr(self, "_view_confirm", None), dict):
            self._drop_view_confirm(reason="target_changed", settle=True)
        else:
            self._clear_view_confirm_state()
        if running and old_binding is not None:
            self._notice("当前任务仍处理「" + old_binding.label() + "」。", "target_changed_for_next")
        elif running:
            self._notice("当前任务仍按原来的方式继续，新的处理对象会在下一个任务生效。",
                         "target_changed_for_next")
        self._save_session(emit=True)
        return True

    def set_target(self, source_id, page_id):
        if self.closed:
            return False
        if not isinstance(source_id, str) or not isinstance(page_id, str):
            return False
        if not source_id or not page_id:
            return False
        if source_id not in self.selected_sources:
            self._notice("这个数据源还没有允许助手使用。请先在「数据源」里允许它。", "target_not_allowed")
            return False
        target = make_target(self.window, source_id, page_id)
        if target is None:
            self._notice("找不到这个页面，或它所在的数据源已经关闭。", "target_invalid")
            return False
        return self._apply_target_change(target)

    def set_target_current(self):
        if self.closed:
            return False
        display = current_display(self.window)
        if not display:
            self._notice(CURRENT_MISSING_MESSAGE, "no_current_page")
            return False
        if display.get("source_id") not in self.selected_sources:
            self._notice(CURRENT_NOT_ALLOWED_MESSAGE, "target_not_allowed")
            return False
        target = make_target(self.window, display.get("source_id"), display.get("page_id"))
        if target is None:
            target = normalize_target(dict(display, pinned_at=_now()))
        if target is None:
            self._notice(CURRENT_MISSING_MESSAGE, "no_current_page")
            return False
        return self._apply_target_change(target)

    def _select_task_target(self, prompt):
        if display_page_request(prompt):
            display = current_display(self.window)
            if not display:
                self._notice(CURRENT_MISSING_MESSAGE, "no_current_page")
                return None
            if display.get("source_id") not in self.selected_sources:
                self._notice(CURRENT_NOT_ALLOWED_MESSAGE, "target_not_allowed")
                return None
            target = make_target(self.window, display.get("source_id"), display.get("page_id"))
            if target is None:
                target = normalize_target(dict(display, pinned_at=_now()))
            if target is not None:
                self._store_target(target)
            return target
        if self._target is not None:
            try:
                status, _reason = target_status(self.window, self.selected_sources, self._target)
            except Exception:
                status = TARGET_UNCONFIRMED
            if status == TARGET_OK:
                return normalize_target(self._target)
            return None
        display = current_display(self.window)
        if display and display.get("source_id") in self.selected_sources:
            target = make_target(self.window, display.get("source_id"), display.get("page_id"))
            if target is None:
                target = normalize_target(dict(display, pinned_at=_now()))
            if target is not None:
                self._store_target(target)
            return target
        return None

    def _update_target_while_running(self, prompt):
        display = current_display(self.window)
        if not display:
            self._notice(CURRENT_MISSING_MESSAGE, "no_current_page")
            return False
        if display.get("source_id") not in self.selected_sources:
            self._notice(CURRENT_NOT_ALLOWED_MESSAGE, "target_not_allowed")
            return False
        target = make_target(self.window, display.get("source_id"), display.get("page_id"))
        if target is None:
            target = normalize_target(dict(display, pinned_at=_now()))
        if target is None:
            self._notice(CURRENT_MISSING_MESSAGE, "no_current_page")
            return False
        return self._apply_target_change(target)

    def _binding_capable(self):
        workspace = getattr(self.window, "left_workspace", None)
        manager = getattr(self.window, "source_manager", None)
        return (callable(getattr(workspace, "page_by_id", None))
                and callable(getattr(manager, "owner_of", None)))

    def _task_needs_target(self, task=None):
        task = task if task is not None else self.task
        if task is not None:
            mode = task.work_mode if task.work_mode in ("analysis", "authoring") else "analysis"
            active = task.state not in FINAL_STATES
        else:
            mode = self.work_mode if self.work_mode in ("analysis", "authoring") else "analysis"
            active = True
        return active and mode == "analysis" and not bool(getattr(self.config, "chat_only", False))

    def _sync_target_guards(self, grant=None):
        grant = self._grant if grant is None else grant
        if grant is None:
            return
        self._configure_grant(grant)
        try:
            grant.binding = self._binding
            required = bool(self._task_needs_target() and self._binding_capable())
            grant.binding_required = required
            grant.target_invalid = bool(required and self._binding is None and self._target is not None)
            grant.view_switch_consented = bool(self._view_switch_consented)
        except Exception:
            pass

    def _activate_binding(self, target):
        self._binding = None
        self._pending_binding_revision = None
        grant = self._grant
        if grant is None or target is None:
            if grant is not None:
                grant.binding = None
            return None
        try:
            binding = build_binding(grant, self.window, target)
        except Exception:
            binding = None
        self._binding = binding
        grant.binding = binding
        return binding

    def _rebuild_binding(self, target, keep_created=False):
        grant = self._grant
        if grant is None or target is None:
            return None
        old = self._binding
        try:
            binding = build_binding(grant, self.window, target)
        except Exception:
            binding = None
        if binding is not None and keep_created and old is not None:
            for pair in list(old.created_pages):
                binding.add_created_page(*pair)
        self._binding = binding
        try:
            grant.binding = binding
        except Exception:
            pass
        return binding

    def _refresh_binding_after_change(self):
        self._pending_binding_revision = None
        binding = self._binding
        if binding is None:
            return False
        target = {"source_id": binding.source_id, "page_id": binding.page_id,
                  "page_title": binding.page_title, "sample_alias": binding.sample_alias,
                  "data_scope_id": binding.data_scope_id, "pinned_at": binding.pinned_at}
        return self._rebuild_binding(target, keep_created=True) is not None

    def _binding_changed_keys(self, binding, new_revision):
        before = self._memory.versions.get(binding.revision) if self._memory is not None else None
        after = self._memory.versions.get(new_revision) if self._memory is not None else None
        if (isinstance(before, dict) and isinstance(after, dict)
                and before.get("target") == after.get("target")):
            return [key for key in ("instance", "scan", "axes", "selections", "page")
                    if before.get(key) != after.get(key)]
        return ["page"]

    def _open_result_page(self, page_id, quiet=False):
        if self.closed or not isinstance(page_id, str) or not page_id:
            return False
        manager = getattr(self.window, "source_manager", None)
        ws = getattr(self.window, "left_workspace", None)
        if manager is None or ws is None:
            return False
        owner = None
        if callable(getattr(manager, "owner_of", None)):
            try:
                owner = manager.owner_of(page_id)
            except Exception:
                owner = None
        if not owner:
            if not quiet:
                self._notice("结果页已经不存在。", "page_missing")
            return False
        if getattr(manager, "active_id", None) != owner:
            activate = getattr(self.window, "activate_source", None)
            ok = False
            if callable(activate):
                try:
                    ok = bool(activate(owner))
                except Exception:
                    ok = False
            if not ok:
                if not quiet:
                    self._notice("暂时无法切换到结果页所在的数据源。", "target_invalid")
                return False
        view_id = None
        if callable(getattr(ws, "view_for_page", None)):
            try:
                view_id = ws.view_for_page(page_id)
            except Exception:
                view_id = None
        view_controller = getattr(self.window, "view_controller", None)
        try:
            if view_id and callable(getattr(view_controller, "on_view_clicked", None)):
                view_controller.on_view_clicked(view_id)
            elif callable(getattr(view_controller, "on_page_drop_requested", None)):
                view_controller.on_page_drop_requested(page_id)
            elif callable(getattr(ws, "activate_page", None)):
                ws.activate_page(page_id)
        except Exception:
            pass
        current = None
        if callable(getattr(ws, "current_spec", None)):
            try:
                current = ws.current_spec()
            except Exception:
                current = None
        current_id = getattr(current, "page_id", None) or getattr(ws, "current_page_id", None)
        if current_id != page_id:
            if not quiet:
                self._notice("视图已满，结果页已保留在页面列表中，可以先关闭一个视图再打开。",
                             "view_limit")
            return False
        self._emit_state()
        return True

    def open_result(self, page_id):
        return self._open_result_page(page_id, quiet=False)

    def _track_result_page(self, name, args, result):
        if not isinstance(result, dict) or not result.get("ok"):
            return
        binding = self._binding
        args = args if isinstance(args, dict) else {}
        default_sid = str((binding.source_id if binding is not None else "")
                          or result.get("source_id") or args.get("source_id") or "")
        pairs = result_pages(name, args, result, default_sid)
        if not pairs:
            return
        for sid, pid in pairs:
            if binding is not None and sid and sid in self.selected_sources:
                binding.add_created_page(sid, pid)
            pair = (sid, pid)
            known = {(item[0], item[1]) for item in self._result_pages}
            if pair not in known:
                self._result_pages.append((sid, pid, page_title(self.window, sid, pid)))
        if (len(pairs) == 1 and binding is not None and binding.is_current(self.window)
                and self._is_foreground()):
            _sid, pid = pairs[0]
            display = current_display(self.window)
            if not display or display.get("page_id") != pid:
                self._open_result_page(pid, quiet=True)

    def _notify_unseen_results(self):
        if not self._result_pages:
            return
        display = current_display(self.window)
        seen = display.get("page_id") if display else None
        manager = getattr(self.window, "source_manager", None)
        unseen = []
        for sid, pid, title in self._result_pages:
            owner = None
            if manager is not None and callable(getattr(manager, "owner_of", None)):
                try:
                    owner = manager.owner_of(pid)
                except Exception:
                    owner = None
            if owner is None or pid == seen:
                continue
            title = page_title(self.window, sid, pid) or title or "结果页"
            unseen.append((sid, pid, title))
        if not unseen:
            return
        sid, pid, title = unseen[-1]
        if len(unseen) > 1:
            text = ("任务已完成，已生成 " + str(len(unseen)) + " 个结果页，最近的是「"
                    + title + "」。")
        else:
            text = "任务已完成，结果页「" + title + "」已生成。"
        self._notice(text, "result_ready", result_page_id=pid, result_title=title)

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
        session.target = normalize_target(self._target) if self._target is not None else None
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

    def _stamp_card_meta(self, card):
        card_id = str(card.get("id") or "")
        if not card_id:
            return card
        meta = self._card_meta.get(card_id)
        if meta is None:
            meta = self._scope_identifiers()
            self._card_meta[card_id] = dict(meta)
        for key in ("session_id", "task_id", "batch_id"):
            if not card.get(key):
                card[key] = meta.get(key, "")
        return card

    def _card_scope_ok(self, card_id, *, task_scoped=True, allow_final=False):
        if self.closed:
            return False
        meta = self._card_meta.get(str(card_id or ""))
        if not isinstance(meta, dict):
            return False
        current = self._scope_identifiers()
        if meta.get("session_id") != current.get("session_id"):
            return False
        if not task_scoped:
            return True
        if meta.get("task_id") != current.get("task_id"):
            return False
        task = self.task
        if task is None or (task.state in FINAL_STATES and not allow_final):
            return False
        return meta.get("batch_id") == (self._batch_id or "")

    def _plugin_card_scope_ok(self, card_id):
        if self.closed:
            return False
        cid = str(card_id or "")
        card = self._cards.get(cid)
        if not isinstance(card, dict) or card.get("kind") != "plugin":
            return False
        current = self._scope_identifiers()
        if self.bound_session_id and card.get("session_id"):
            if str(card.get("session_id")) != str(current.get("session_id")):
                return False
        meta = self._card_meta.get(cid)
        if isinstance(meta, dict) and self.bound_session_id:
            if meta.get("session_id") != current.get("session_id"):
                return False
        return True

    def is_card_live(self, card_id):
        """Whether one card is an open, in-scope card of this controller run."""
        cid = str(card_id or "")
        if self.closed or not cid:
            return False
        card = self._cards.get(cid)
        kind = str(card.get("kind") or "") if isinstance(card, dict) else ""
        if kind == "plugin" or cid in self._plugin_records:
            return self._plugin_card_scope_ok(cid)
        if cid in self._permission_cards:
            rec = self._permission_cards[cid]
            if not isinstance(rec, dict) or rec.get("status") != "open":
                return False
        elif self._open_question and str(self._open_question.get("card_id")) == cid:
            rec = self._open_question
        elif self._open_plan and str(self._open_plan.get("card_id")) == cid:
            rec = self._open_plan
            if str(rec.get("status") or "draft") != "draft":
                return False
        elif self._open_choice and str(self._open_choice.get("card_id")) == cid:
            rec = self._open_choice
        elif self._path_failure_card and str(self._path_failure_card) == cid:
            rec = self._choice_cards.get(cid)
            if not isinstance(rec, dict) or rec.get("status") != "open":
                return False
        elif cid in self._skill_cards:
            rec = self._skill_cards[cid]
            if not isinstance(rec, dict):
                return False
            if str((rec.get("card") or {}).get("status") or "open") != "open":
                return False
            return self._card_scope_ok(cid, allow_final=True)
        elif cid in self._restore_choice_cards:
            rec = self._restore_choice_cards[cid]
            if not isinstance(rec, dict) or rec.get("status") != "open":
                return False
        else:
            return False
        return self._card_scope_ok(cid)

    def _emit_card(self, card):
        if not isinstance(card, dict) or not card.get("kind") or not card.get("id"):
            return
        if self.closed:
            return
        card = _safe_json(card)
        card_id = str(card["id"])
        self._stamp_card_meta(card)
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
        if (name == "manage_view" and isinstance(args, dict)
                and args.get("action") == "new" and isinstance(result, dict) and result.get("ok")):
            self._blank_view_requested = False
            self._blank_view_consented = False
            if self._grant is not None:
                try:
                    self._grant.blank_view_requested = False
                    self._grant.blank_view_consented = False
                except Exception:
                    pass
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
        self._abandon_deferred("reset")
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
        self._skill_cards = {}
        self._plugin_records = {}
        self._cards = {}
        self._card_meta = {}
        self._live_token = None
        self._waiting_background = None
        self._background_wait_since = None
        self._pending_reply_text = None
        self._resume_prompt = None
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._pending_intent_directives = []
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._clear_view_confirm_state()
        self._binding = None
        self._pending_binding_revision = None
        self._result_pages = []
        self._background_tokens = {}
        self._in_flight_step = None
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
        self._conflict_hold = None
        self._conflict_wait = None
        self._conflict_override = None
        self._conflict_active_call_id = ""
        self._conflict_call_meta = {}

    def select_session(self, session_id):
        if self.closed:
            return False
        if self.task is not None and self.task.state in ACTIVE_STATES and not self._restorable_pending:
            return False
        old_sid = self._session_id()
        self._note_conflict_task_end()
        if self._conflict_owned and self.conflicts is not None and old_sid:
            try:
                self.conflicts.release_session(old_sid)
            except Exception:
                pass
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
        self.bound_session_id = session.id
        if self.conflicts is not None:
            try:
                self.conflicts.register_session(session.id)
            except Exception:
                pass
        self._target = normalize_target(getattr(session, "target", None))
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
        self._new_batch()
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
        if (self._binding is not None and self.task is not None
                and self.task.state not in FINAL_STATES
                and self._binding.source_id not in self.selected_sources):
            self._stop_binding_lost("revoked")
            return
        grant = self._grant
        if self._deferred is not None:
            self._cancel_deferred_for_stop(reason=str(reason or "grant_changed"),
                                           settle=True, close_turn=True)
            if self.task is not None and self.task.state == WAITING_BACKGROUND:
                try:
                    self._transition(RUNNING, "授权已变化")
                except Exception:
                    pass
            self._pending_turn_prompt = ("数据源或目录授权已变化，之前的后台计算已取消；"
                                         "请基于当前已授权范围重新规划并继续。")
            self._pending_turn_reset_segment = False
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
        close_sid = self._session_id()
        self._note_conflict_task_end()
        if self.task is not None and self.task.state not in FINAL_STATES:
            try:
                if self.task.state in ACTIVE_STATES:
                    transition(self.task, PAUSED, "窗口关闭，进度已保存")
            except ValueError:
                self.task.state = PAUSED
                self.task.reason = "窗口关闭，进度已保存"
            if self._deferred is not None:
                self._cancel_deferred_for_stop(reason="closed", settle=True)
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
            self._clear_view_confirm_state()
            if isinstance(self._conflict_hold, dict) and self._conflict_hold.get("status") == "open":
                rec = self._conflict_hold
                card = dict(rec.get("card") or {}, status="resolved",
                            choice={"option": "session_closed", "text": "会话已关闭"})
                rec["card"] = card
                rec["status"] = "resolved"
                self._emit_card(card)
                self._choice_cards.pop(str(rec.get("card_id") or ""), None)
                call = rec.get("call") or {}
                receipt = failure("session_closed", executed=False,
                                  message="这个对话已经关闭，这一步不会执行。",
                                  hint="这一步没有执行。",
                                  next_action="停止这次操作，不改动任何内容。")
                if rec.get("turn") is not None and call:
                    self._settle_turn_call(rec.get("turn"), call, receipt)
                if call:
                    self._record_tool(call.get("name") or "", call.get("args") or {}, receipt,
                                      call_id=call.get("call_id") or "", summary="未执行（已关闭）")
                self._conflict_hold = None
            if isinstance(self._conflict_wait, dict):
                rec = self._conflict_wait
                self._conflict_wait = None
                call = rec.get("call") or {}
                receipt = failure("session_closed", executed=False,
                                  message="这个对话已经关闭，这一步不会执行。",
                                  hint="这一步没有执行。",
                                  next_action="停止这次操作，不改动任何内容。")
                if rec.get("turn") is not None and call:
                    self._settle_turn_call(rec.get("turn"), call, receipt)
                if call:
                    self._record_tool(call.get("name") or "", call.get("args") or {}, receipt,
                                      call_id=call.get("call_id") or "", summary="未执行（已关闭）")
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
        if self._deferred is not None:
            self._abandon_deferred("closed")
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
        if not self.managed:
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
        self._conflict_hold = None
        self._conflict_wait = None
        if self._conflict_owned and self.conflicts is not None and close_sid:
            try:
                self.conflicts.release_session(close_sid)
            except Exception:
                pass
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
        if state in FINAL_STATES:
            self._note_conflict_task_end()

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
        if self.closed:
            return False
        cid = str(card_id)
        self._drop_view_confirm_for_other_card(cid)
        rec = self._permission_cards.get(cid)
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return False
        if not self._card_scope_ok(cid):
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
        if self.closed:
            return False
        cid = str(card_id)
        self._drop_view_confirm_for_other_card(cid)
        rec = self._permission_cards.get(cid)
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return False
        if not self._card_scope_ok(cid):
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

    def _latest_user_text(self):
        session = self.session
        entries = getattr(session, "entries", None)
        if not isinstance(entries, list):
            return ""
        for entry in reversed(entries):
            if not isinstance(entry, dict) or entry.get("kind") != "user":
                continue
            text = entry.get("text")
            if isinstance(text, str) and text.strip():
                return text
        return ""

    def _record_intent_user(self, prompt):
        snapshot = self._snapshot_skills()
        entry = self._make_user_entry(prompt, snapshot)
        self._record_entry(entry, save=False)
        return entry

    def _track_blank_view_user(self, prompt):
        if blank_view_request(prompt):
            self._blank_view_requested = True
            return
        if self._blank_view_requested and has_consent(prompt):
            self._blank_view_consented = True

    def _track_view_consent(self, prompt):
        record = getattr(self, "_view_confirm", None)
        if not isinstance(record, dict) or record.get("status") != "open":
            return False
        if _view_confirm_negative(prompt):
            return False
        if has_affirmative(prompt):
            self._view_switch_consented = True
            return True
        return False

    def _clear_view_confirm_state(self):
        self._view_confirm = None
        self._view_confirm_pending = False
        self._view_switch_consented = False
        grant = getattr(self, "_grant", None)
        if grant is not None:
            try:
                grant.view_switch_consented = False
            except Exception:
                pass

    def _finish_view_confirm_card(self, rec, option, text):
        card_id = str(rec.get("card_id") or "")
        card = dict(rec.get("card") or {}, status="resolved",
                    choice={"option": option, "text": str(text or "")[:200]})
        rec["card"] = card
        rec["status"] = "resolved"
        if card_id:
            self._emit_card(card)
            choices = getattr(self, "_choice_cards", None)
            if isinstance(choices, dict):
                choices.pop(card_id, None)
        if getattr(self, "_open_choice", None) is rec:
            self._open_choice = None
        if getattr(self, "_awaiting", None) is rec:
            self._awaiting = None
        self._view_confirm = None
        self._view_confirm_pending = False
        self._view_switch_consented = False
        grant = getattr(self, "_grant", None)
        if grant is not None:
            try:
                grant.view_switch_consented = False
            except Exception:
                pass
        self._leave_wait()

    def _drop_view_confirm(self, reason="cleared", settle=False, text=""):
        rec = self._view_confirm
        if not isinstance(rec, dict):
            self._clear_view_confirm_state()
            return None
        self._finish_view_confirm_card(rec, "stay", text)
        if settle:
            call = rec.get("call") or {}
            turn = rec.get("turn")
            task = self.task
            receipt = failure("view_confirm_declined", executed=False,
                              message=_VIEW_CONFIRM_DECLINED_MESSAGE,
                              hint=_VIEW_CONFIRM_DECLINED_MESSAGE,
                              next_action=_VIEW_CONFIRM_DECLINED_NEXT,
                              reason=str(reason or "user_declined"))
            if turn is not None and call:
                self._settle_turn_call(turn, call, receipt)
            if call and task is not None:
                self._record_tool(call.get("name") or "manage_view", call.get("args") or {},
                                  receipt, call_id=call.get("call_id") or "",
                                  summary="用户暂不切换画面")
            if task is not None and task.state == WAITING_ANSWER:
                try:
                    self._transition(RUNNING, "用户暂不切换画面")
                except Exception:
                    pass
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
        return rec

    def _drop_view_confirm_for_other_card(self, card_id, text=""):
        record = getattr(self, "_view_confirm", None)
        if not isinstance(record, dict):
            return False
        if str(record.get("card_id")) == str(card_id):
            return False
        self._drop_view_confirm(reason="other_card", settle=True, text=text)
        return True

    def _open_view_confirm_card(self, call_id, name, args, turn, result=None):
        binding = self._binding
        if binding is None:
            return None
        card_id = "choice-" + uuid.uuid4().hex[:10]
        target_sid = str(binding.source_id)
        target_pid = str(binding.page_id)
        target_alias = str(binding.sample_alias or "")
        target_title = str(binding.page_title or "")
        target_label_text = ""
        if isinstance(result, dict):
            target_sid = str(result.get("target_source_id") or target_sid)
            target_pid = str(result.get("target_page_id") or target_pid)
            target_alias = str(result.get("target_sample_alias") or target_alias)
            target_title = str(result.get("target_page_title") or target_title)
            target_label_text = str(result.get("target_label") or "").strip()
        if (target_sid != str(binding.source_id) or target_pid != str(binding.page_id)):
            try:
                manager = getattr(self.window, "source_manager", None)
                getter = getattr(manager, "get", None) if manager is not None else None
                source = getter(target_sid) if callable(getter) else None
                if source is not None:
                    alias = str(getattr(source, "alias", "") or "").strip()
                    if alias:
                        target_alias = alias
                title = page_title(self.window, target_sid, target_pid)
                if title:
                    target_title = title
                target_label_text = ""
            except Exception:
                pass
        label = target_label_text or target_label(target_alias, target_title)
        prompt = "需要切到「" + label + "」才能继续。"
        if isinstance(result, dict):
            # The operations layer names the page this call would show, which may differ from the binding.
            message = str(result.get("message") or "").strip()
            if message and str(result.get("reason") or "") != "focus_changed":
                prompt = message
        options = [
            {"id": "switch", "label": "切过去", "reason": "", "recommended": False,
             "enabled": True, "disabled_reason": ""},
            {"id": "stay", "label": "先不切", "reason": "", "recommended": True,
             "enabled": True, "disabled_reason": ""},
        ]
        card = {"kind": "choice", "id": card_id, "status": "open", "prompt": prompt,
                "context": "主窗口现在显示的是别的页面；切换画面需要先征得你的同意。",
                "options": options, "allow_text": True}
        call = {"call_id": call_id, "name": name, "args": dict(args or {})}
        rec = {"card_id": card_id, "card": card, "kind": "view_confirm", "status": "open",
               "call": call, "turn": turn, "source_id": target_sid,
               "page_id": target_pid, "action": str((args or {}).get("action") or ""),
               "args": dict(args or {})}
        self._view_confirm = rec
        self._view_confirm_pending = True
        self._view_switch_consented = False
        self._choice_cards[card_id] = rec
        self._open_choice = rec
        self._awaiting = rec
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_ANSWER, "等待用户确认切换画面")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()
        self._save_session(emit=False)
        return rec

    def _resolve_view_confirm(self, consent, *, via="card", text=""):
        rec = self._view_confirm
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return False
        call = rec.get("call") or {}
        turn = rec.get("turn")
        self._finish_view_confirm_card(rec, "switch" if consent else "stay", text)
        task = self.task
        if consent:
            self._view_switch_consented = True
            grant = getattr(self, "_grant", None)
            if grant is not None:
                try:
                    grant.view_switch_consented = True
                except Exception:
                    pass
            if task is not None and task.state == WAITING_ANSWER:
                try:
                    self._transition(RUNNING, "用户同意切换画面")
                except Exception:
                    pass
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=False)
            if call.get("name"):
                if (call.get("name") in ("operate_control", "create_result")
                        and rec.get("page_id")):
                    if not self._open_result_page(str(rec.get("page_id")), quiet=False):
                        failed = failure(
                            "stale_target", reason="focus_changed", executed=False,
                            requires_user=True,
                            message="暂时无法切换到目标页面，请先关闭一个视图后再试。",
                            hint="暂时无法切换画面。",
                            next_action="请用户先关闭一个视图后，再次请求这一步。")
                        if turn is not None and call:
                            self._settle_turn_call(turn, call, failed)
                        if call:
                            self._record_tool(call.get("name") or "", call.get("args") or {},
                                              failed, call_id=call.get("call_id") or "",
                                              summary="无法切换画面")
                        if task is not None and task.state == WAITING_ANSWER:
                            try:
                                self._transition(RUNNING, "无法切换画面")
                            except Exception:
                                pass
                        if self._goal_card_id:
                            self._update_goal_card()
                        self._save_session(emit=True)
                        return True
                try:
                    self._execute_tool_call(call.get("call_id"), call.get("name"),
                                            call.get("args") or {}, turn)
                finally:
                    self._view_switch_consented = False
                    grant = getattr(self, "_grant", None)
                    if grant is not None:
                        try:
                            grant.view_switch_consented = False
                        except Exception:
                            pass
            else:
                self._clear_view_confirm_state()
            self._save_session(emit=True)
            return True
        receipt = failure("view_confirm_declined", executed=False,
                          message=_VIEW_CONFIRM_DECLINED_MESSAGE,
                          hint=_VIEW_CONFIRM_DECLINED_MESSAGE,
                          next_action=_VIEW_CONFIRM_DECLINED_NEXT,
                          reason=str(via or "user_declined"))
        if turn is not None and call:
            self._settle_turn_call(turn, call, receipt)
        if call:
            self._record_tool(call.get("name") or "manage_view", call.get("args") or {},
                              receipt, call_id=call.get("call_id") or "",
                              summary="用户暂不切换画面")
        if task is not None and task.state == WAITING_ANSWER:
            try:
                self._transition(RUNNING, "用户暂不切换画面")
            except Exception:
                pass
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        return True

    def _sync_intent_guards(self, grant=None):
        grant = self._grant if grant is None else grant
        if grant is None:
            return
        try:
            grant.cancelled_steps = tuple(self._cancelled_steps)
            grant.blank_view_requested = bool(self._blank_view_requested)
            grant.blank_view_consented = bool(self._blank_view_consented)
            grant.view_switch_consented = bool(self._view_switch_consented)
        except Exception:
            pass

    def _intent_context(self):
        task = self.task
        active = bool(task is not None and task.state not in FINAL_STATES
                      and not self._restorable_pending)
        pending, done = [], []

        def add_step(title, is_done):
            title = str(title or "").strip()
            if not title:
                return
            if title in pending:
                pending.remove(title)
            if title in done:
                done.remove(title)
            (done if is_done else pending).append(title)

        steps = []
        if isinstance(self._plan_record, dict):
            card = self._plan_record.get("card")
            if isinstance(card, dict) and isinstance(card.get("steps"), list):
                steps = card.get("steps") or []
        if not steps and task is not None:
            steps = task.steps or []
        for step in steps:
            if isinstance(step, dict):
                title = step.get("text") or step.get("title") or ""
                marker = str(step.get("status") or "").strip().lower()
                is_step_done = bool(
                    step.get("done") is True or step.get("completed") is True
                    or marker in ("done", "completed", "passed", "finished", "完成", "已执行")
                )
            else:
                title = step
                is_step_done = False
            add_step(title, is_step_done)
        if task is not None:
            for criterion in self._criteria():
                add_step(getattr(criterion, "text", ""),
                         getattr(criterion, "state", "") == PASSED)
        parts = []
        rec = self._open_question
        if isinstance(rec, dict):
            for question in rec.get("questions") or []:
                if isinstance(question, dict):
                    for key in ("prompt", "context"):
                        value = str(question.get(key) or "").strip()
                        if value:
                            parts.append(value)
            if not parts and isinstance(rec.get("card"), dict):
                for key in ("prompt", "context"):
                    value = str(rec["card"].get(key) or "").strip()
                    if value:
                        parts.append(value)
        if not parts and isinstance(self._ambiguous_pending, dict):
            value = str(self._ambiguous_pending.get("ask") or "").strip()
            if value:
                parts.append(value)
        if not parts and isinstance(self._open_choice, dict):
            card = self._open_choice.get("card")
            if isinstance(card, dict):
                for key in ("prompt", "context"):
                    value = str(card.get(key) or "").strip()
                    if value:
                        parts.append(value)
        return IntentContext(
            task_active=active,
            restorable_pending=bool(self._restorable_pending),
            state=str(task.state) if task is not None else "",
            open_question=" ".join(parts).strip(),
            pending_steps=tuple(pending),
            done_steps=tuple(done),
            ambiguous_pending=bool(self._ambiguous_pending),
        )

    def _cancel_step_directive(self, step, step_done=False):
        step = str(step or "当前这一步")
        if step_done:
            return (f"用户取消了「{step}」这一步。这一步已经执行或已生效，请先用一句话向用户说明现状，"
                    "不要回滚或改动已有结果；请不要重复执行它，按剩余目标继续。")
        return (f"用户取消了「{step}」这一步。请不要执行它，按剩余目标继续；"
                "如果这一步已经执行或已生效，先用一句话向用户说明现状，不要回滚或改动已有结果。")

    def _resume_and_deliver(self, prompt, entry=None):
        """Resume a paused task and pass the user text to the model as an ordinary message."""
        task = self.task
        if task is None or task.state != PAUSED:
            return False
        if not self.resume():
            return False
        task = self.task
        if task is None or task.state in FINAL_STATES or task.state == PAUSED:
            return False
        if self._open_question is not None:
            return True
        if task.state == WAITING_PLAN and self._open_plan is not None:
            snapshot = self._snapshot_skills()
            self._add_task_skills(snapshot)
            if entry is None:
                entry = self._make_user_entry(prompt, snapshot)
                entry["pending"] = True
                self._record_entry(entry)
            self._queued_appends.append({"text": prompt, "entry": entry})
            if snapshot and self.skills:
                self.skills = []
                self._emit_state()
            return True
        if self._held_calls:
            self._supersede_remaining_held("superseded_by_user")
        if self._turn is not None:
            self._close_turn("intent_resume")
        self._pending_turn_prompt = prompt
        self._pending_turn_reset_segment = False
        self._save_session(emit=False)
        return True

    def _handle_ambiguous_text(self, prompt):
        """User replied to an ambiguous pause without choosing skip or stop."""
        self._ambiguous_pending = None
        if not self._restorable_pending:
            self._track_blank_view_user(prompt)
        self._pending_intent_directives.append(
            "用户没有直接回答澄清问题；请按用户的新消息继续，不要重复追问同一个问题。")
        task = self.task
        rec = self._open_question
        if (isinstance(rec, dict) and rec.get("card_id")
                and isinstance(rec.get("card"), dict)
                and str(rec["card"].get("status") or "open") == "open"):
            if self._supplement_question(rec["card_id"], prompt):
                if task is not None and task.state == PAUSED:
                    self.resume()
                return True
        if self._open_choice is not None:
            self._cancel_choice_call("intent_resume")
        entry = self._record_intent_user(prompt)
        if task is not None and task.state == PAUSED:
            self._resume_and_deliver(prompt, entry)
        elif task is not None and task.state not in FINAL_STATES:
            snapshot = self._snapshot_skills()
            self._add_task_skills(snapshot)
            self._queued_appends.append({"text": prompt, "entry": entry})
            if snapshot and self.skills:
                self.skills = []
                self._emit_state()
        return True

    def _handle_intent_text(self, prompt, *, allow_ambiguous=True):
        context = self._intent_context()
        decision = classify(prompt, context)
        if decision.kind == INTENT_NONE:
            if context.ambiguous_pending:
                return self._handle_ambiguous_text(prompt)
            if (not context.task_active and not self._restorable_pending
                    and looks_like_cancel_command(prompt)):
                self._record_intent_user(prompt)
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
                return True
            return False
        task = self.task
        active = context.task_active
        if not self._restorable_pending:
            self._track_blank_view_user(prompt)
        if decision.kind == INTENT_STOP:
            if self._restorable_pending:
                self._ambiguous_pending = None
                self._record_intent_user(prompt)
                return bool(self.restore_end())
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if active:
                self.stop()
            else:
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
            return True
        if decision.kind == INTENT_PAUSE:
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if self._restorable_pending:
                self._notice("上一次的任务还没结束。请先选择「继续」或「结束任务」。", "restore_pending")
            elif active:
                self.pause(notice="好的，先暂停。进度已保留，随时可以继续。")
            else:
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
            return True
        if decision.kind == INTENT_RESUME:
            if task is not None and task.state == PAUSED:
                was_ambiguous = bool(self._ambiguous_pending)
                self._ambiguous_pending = None
                rec = self._open_question
                if was_ambiguous and isinstance(rec, dict) and rec.get("card_id"):
                    card = rec.get("card") if isinstance(rec.get("card"), dict) else {}
                    if str(card.get("status") or "open") == "open":
                        if self._supplement_question(rec["card_id"], prompt):
                            if self.resume():
                                self._notice("好的，继续。", "resumed")
                            return True
                if was_ambiguous and self._open_choice is not None:
                    self._cancel_choice_call("intent_resume")
                entry = self._record_intent_user(prompt)
                if was_ambiguous:
                    if self._resume_and_deliver(prompt, entry):
                        self._notice("好的，继续。", "resumed")
                    return True
                if self.resume():
                    self._notice("好的，继续。", "resumed")
                return True
            if context.ambiguous_pending:
                self._ambiguous_pending = None
            return False
        if decision.kind == INTENT_CANCEL_STEP:
            if not active:
                if not self._restorable_pending and not looks_like_cancel_command(prompt):
                    return False
                self._ambiguous_pending = None
                self._record_intent_user(prompt)
                if self._restorable_pending:
                    self._notice("上一次的任务还没结束。请先选择「继续」或「结束任务」。", "restore_pending")
                else:
                    self._notice("好的，现在没有正在进行的任务。", "no_active_task")
                return True
            was_ambiguous = bool(self._ambiguous_pending)
            stored = self._ambiguous_pending if isinstance(self._ambiguous_pending, dict) else {}
            steps = []
            for item in (decision.steps or ()):
                value = str(item or "").strip()
                if value and value not in steps:
                    steps.append(value)
            if not steps and decision.step:
                value = str(decision.step).strip()
                if value:
                    steps.append(value)
            if not steps and stored.get("step"):
                value = str(stored.get("step") or "").strip()
                if value:
                    steps.append(value)
            if not steps:
                steps.append("当前这一步")
            done_steps = set()
            for item in (decision.done_steps or ()):
                value = str(item or "").strip()
                if value:
                    done_steps.add(value)
            if not (decision.steps or decision.step):
                if stored.get("step_done") and stored.get("step"):
                    done_steps.add(str(stored.get("step") or "").strip())
            elif decision.step_done and decision.step:
                done_steps.add(str(decision.step).strip())
            self._ambiguous_pending = None
            for step in steps:
                step_done = step in done_steps
                if not step_done and step not in self._cancelled_steps:
                    self._cancelled_steps.append(step)
                self._pending_intent_directives.append(self._cancel_step_directive(step, step_done))
            if was_ambiguous:
                if self._open_question is not None:
                    self._cancel_question_call("intent_skip")
                if self._open_choice is not None:
                    self._cancel_choice_call("intent_skip")
                if self.task is not None and self.task.state == PAUSED:
                    self.resume()
            return False
        if decision.kind == INTENT_AMBIGUOUS:
            if not allow_ambiguous:
                # The message already answered a view-switch confirmation; do not re-ask the task question.
                return False
            was_ambiguous = bool(self._ambiguous_pending)
            stored = self._ambiguous_pending if isinstance(self._ambiguous_pending, dict) else {}
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if active:
                self.pause(silent=True)
                if was_ambiguous and stored:
                    step = str(stored.get("step") or decision.step or "")
                    ask = str(stored.get("ask") or decision.ask
                              or "是跳过当前这一步，还是整个任务都停下？")
                    step_done = bool(stored.get("step_done", decision.step_done))
                else:
                    step = str(decision.step or "")
                    ask = str(decision.ask or "是跳过当前这一步，还是整个任务都停下？")
                    step_done = bool(decision.step_done)
                self._ambiguous_pending = {"step": step, "ask": ask, "step_done": step_done}
                self._notice(ask, "intent_ambiguous")
            elif self._restorable_pending:
                self._notice("上一次的任务还没结束。请先选择「继续」或「结束任务」。", "restore_pending")
            else:
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
            return True
        return False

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
        view_text_resolved = False
        view_record = getattr(self, "_view_confirm", None)
        if (isinstance(view_record, dict) and view_record.get("status") == "open"
                and self.task is not None and self.task.state not in FINAL_STATES
                and not self._restorable_pending):
            if _view_confirm_negative(prompt):
                # Declining the switch must not swallow the rest of the message.
                self._resolve_view_confirm(False, via="text_declined", text=prompt)
                view_text_resolved = True
            elif has_affirmative(prompt):
                self._resolve_view_confirm(True, via="text_affirmative")
                return True
            else:
                self._resolve_view_confirm(False, via="text_other", text=prompt)
                view_text_resolved = True
        conflict_record = getattr(self, "_conflict_hold", None)
        if (isinstance(conflict_record, dict) and conflict_record.get("status") == "open"
                and self.task is not None and self.task.state not in FINAL_STATES
                and not self._restorable_pending):
            option = self._conflict_option_from_text(prompt, conflict_record.get("action"))
            if option:
                return self._resolve_conflict_hold(option, text=prompt)
        if self._handle_intent_text(prompt, allow_ambiguous=not view_text_resolved):
            return True
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择「继续」或「结束任务」。", "restore_pending")
            return False
        task = self.task
        if task is not None and task.state not in FINAL_STATES:
            self._track_blank_view_user(prompt)
            if display_page_request(prompt):
                snapshot = self._snapshot_skills()
                entry = self._make_user_entry(prompt, snapshot)
                self._record_entry(entry)
                if self._task_needs_target():
                    self._update_target_while_running(prompt)
                return True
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
            self._notice("已达到本会话用量上限，请提高上限或新建会话。", "budget_exceeded")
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
        chat_only = bool(getattr(self.config, "chat_only", False))
        needs_target = work_mode == "analysis" and not chat_only
        task_target = self._select_task_target(prompt) if needs_target else None
        self._reset_runtime()
        self._track_blank_view_user(prompt)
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
        self._new_batch()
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
        self._activate_binding(task_target)
        self._conflict_task_start(self._binding)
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
        grant.conflict_gate = (lambda name, args, context, _grant=grant:
                               self._conflict_gate(_grant, name, args, context))
        grant.conflict_auto_name = self._export_auto_name
        grant.session_foreground = self._is_foreground()
        grant.last_user_text = self._latest_user_text()
        self._sync_intent_guards(grant)
        self._sync_target_guards(grant)
        return grant

    def pause(self, *, notice=None, silent=False):
        if self.closed:
            return False
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择继续或结束任务。", "restore_pending")
            return False
        task = self.task
        if task is None or task.state in FINAL_STATES:
            return False
        if task.state == PAUSED:
            if notice and not silent:
                self._notice(notice, "paused")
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
        if not silent:
            self._notice(notice or "任务已暂停；正在进行的操作会在安全点收尾，已确认的结果会保留。",
                         "paused")
        self._save_session(emit=True)
        return True

    def resume(self):
        if self.closed:
            return False
        self._ambiguous_pending = None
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
        if self._pending_binding_revision is not None:
            self._refresh_binding_after_change()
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
        elif target == WAITING_BACKGROUND and (self._waiting_background or self._deferred is not None):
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
                self._pending_turn_reset_segment = True
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        return True

    def stop(self):
        return self._stop_task()

    def _stop_binding_lost(self, reason):
        if self.closed:
            return False
        if self._restorable_pending:
            return self.restore_end()
        task = self.task
        if task is None or task.state in FINAL_STATES:
            return False
        binding = self._binding
        sample = binding.sample_alias if binding is not None else ""
        title = binding.page_title if binding is not None else ""
        if binding is not None:
            title = page_title(self.window, binding.source_id, binding.page_id) or title
        note = lost_notice(sample, title, reason)
        return self._stop_task(note=note, code="target_invalid",
                               detail="处理对象失效原因：" + str(reason or "unavailable"))

    def _stop_task(self, note=None, code="stopped", detail=None):
        if self.closed:
            return False
        if self._restorable_pending:
            return self.restore_end()
        task = self.task
        if task is None or task.state in FINAL_STATES:
            self._queued_appends = []
            return False
        finishing = bool(self._in_flight_step is not None)
        if self._waiting_background and self._background_running():
            finishing = True
        if self._deferred is not None:
            finishing = True
        self._task_token += 1
        self._cancel_event.set()
        stop_call = None
        stop_turn = None
        stop_receipt = failure("stopped", executed=False,
                               message="这项任务已经停止，这一步没有执行。",
                               hint="任务已停止。",
                               next_action="不要改动任何内容；如用户需要，请用户重新发起任务。")
        if isinstance(getattr(self, "_conflict_hold", None), dict) \
                and self._conflict_hold.get("status") == "open":
            rec = self._conflict_hold
            card = dict(rec.get("card") or {}, status="resolved",
                        choice={"option": "stopped", "text": "任务已停止"})
            rec["card"] = card
            rec["status"] = "resolved"
            self._emit_card(card)
            self._choice_cards.pop(str(rec.get("card_id") or ""), None)
            if getattr(self, "_open_choice", None) is rec:
                self._open_choice = None
            if getattr(self, "_awaiting", None) is rec:
                self._awaiting = None
            self._conflict_hold = None
            stop_call = rec.get("call") or {}
            stop_turn = rec.get("turn")
        elif isinstance(getattr(self, "_conflict_wait", None), dict):
            rec = self._conflict_wait
            self._conflict_wait = None
            stop_call = rec.get("call") or {}
            stop_turn = rec.get("turn")
        if stop_call:
            if stop_turn is not None:
                self._settle_turn_call(stop_turn, stop_call, stop_receipt)
            self._record_tool(stop_call.get("name") or "", stop_call.get("args") or {},
                              stop_receipt, call_id=stop_call.get("call_id") or "",
                              summary="未执行（已停止）")
        if self._deferred is not None:
            self._cancel_deferred_for_stop(reason="stopped", settle=True)
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._clear_view_confirm_state()
        self._pending_intent_directives = []
        self._background_tokens = {}
        self._plan_no_card_retry = False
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
        for card_id, rec in list(self._skill_cards.items()):
            if not isinstance(rec, dict):
                continue
            card = rec.get("card")
            if isinstance(card, dict) and str(card.get("status") or "open") == "open":
                card = dict(card, status="cancelled")
                rec["card"] = card
                self._emit_card(card)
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
        if note is None:
            note = "好的，已停止。"
            if kept:
                note += "已完成的结果保留在原处：" + "、".join(kept[:8]) + "。"
            if finishing:
                note += "还有一步正在收尾，完成后不会再改动任何内容。"
        if detail is None:
            detail = "已发出的模型请求可能计费，已完成的写入不会撤销。"
        self._release_grant(end_turn=True)
        self._memory = None
        self.builtin = None
        self._binding = None
        self._pending_binding_revision = None
        if self._open_plan is None and self.session is not None:
            self.session.work_mode = self.work_mode
        self._notice(note, code, detail=detail)
        self._save_session(emit=True)
        return True

    def _cancel_background(self):
        for session in [self._grant] + list(self._mcp_sessions):
            if session is not None:
                try:
                    session.tasks.cancel_all()
                except Exception:
                    pass

    # ------------------------------------------------------------------ deferred tools (3B)

    def _configure_grant(self, grant):
        if grant is None:
            return
        try:
            active = self.jobs is not None
            grant.defer = True if active else None
            grant.project_host = self._project_host_instance() if active else None
            grant.oneshot_runner = self._oneshot_runner
            grant.deferred_timeouts = self.deferred_timeouts
            grant.deferred_task = self._deferred_task_hook if active else None
        except Exception:
            pass

    def _deferred_ids_for(self, rec):
        ids = []
        if not isinstance(rec, dict):
            return ids
        for key in ("deferred_id", "job_id"):
            value = rec.get(key)
            if value and str(value) not in ids:
                ids.append(str(value))
        for value in rec.get("job_ids") or ():
            if value and str(value) not in ids:
                ids.append(str(value))
        numeric = rec.get("numeric")
        call = rec.get("call")
        if isinstance(call, DeferredCall) and isinstance(call.numeric, dict):
            numeric = call.numeric
        if isinstance(numeric, dict):
            handle = numeric.get("handle")
            tid = getattr(handle, "task_id", "")
            if tid and str(tid) not in ids:
                ids.append(str(tid))
        return ids

    def _deferred_task_hook(self, action, task_id):
        rec = self._deferred
        if not isinstance(rec, dict):
            return None
        wanted = str(task_id or "")
        ids = self._deferred_ids_for(rec)
        if wanted not in ids and wanted not in (self._task_identifier(), str(self._batch_id)):
            return None
        if action == "status":
            return self._deferred_status_payload(rec, wanted)
        if action == "stop":
            if rec.get("stop_requested"):
                return {"ok": False, "task_id": wanted[:64], "executed": False}
            rec["stop_requested"] = "task_stopped"
            cancelled = self._cancel_deferred_handle(rec)
            return {"ok": bool(cancelled), "task_id": wanted[:64], "executed": False}
        return None

    def _deferred_status_payload(self, rec, wanted):
        call = rec.get("call")
        state, progress, note, error_code = "running", 0.0, "", ""
        if isinstance(call, DeferredCall) and call.is_numeric:
            done, nstate, nprogress, nmessage, raw = call.poll_numeric()
            state = str(nstate or "running")
            progress = float(nprogress or 0.0)
            note = str(nmessage or "")
            if done and isinstance(raw, dict) and not raw.get("ok"):
                error_code = str(raw.get("error_code") or raw.get("code") or "")
        else:
            handle = rec.get("job")
            if handle is not None:
                state = str(getattr(handle, "state", "running") or "running")
                progress = float(getattr(handle, "progress", 0.0) or 0.0)
                note = str(getattr(handle, "message", "") or "")
                error_code = str(getattr(handle, "error_code", "") or "")
        return {"ok": True, "task_id": wanted[:64], "state": state,
                "progress": progress, "note": note[:200], "error_code": error_code,
                "phase": str(rec.get("phase") or ""),
                "deferred_id": str(rec.get("deferred_id") or ""), "result": None}

    def _touch_deferred_background(self, rec, *, state, progress, note):
        if self.task is None:
            return
        did = str(rec.get("deferred_id") or rec.get("job_id") or "")
        if not did:
            return
        if not isinstance(self.task.background, dict):
            self.task.background = {}
        state_text = str(state or "running")
        entry = {"task_id": did, "state": state_text,
                 "progress": float(progress or 0.0), "note": str(note or "")[:200],
                 "phase": str(rec.get("phase") or ""),
                 "status": {"task_id": did, "state": state_text,
                            "progress": float(progress or 0.0),
                            "note": str(note or "")[:200]}}
        self.task.background[did] = entry

    def _mark_deferred_background(self, rec, state):
        if self.task is None or not isinstance(self.task.background, dict):
            return
        for did in self._deferred_ids_for(rec):
            entry = self.task.background.get(did)
            if isinstance(entry, dict):
                entry["state"] = str(state or "cancelled")
                status = entry.get("status")
                if isinstance(status, dict):
                    status["state"] = str(state or "cancelled")

    def _cancel_deferred_handle(self, rec):
        call = rec.get("call") if isinstance(rec, dict) else None
        if isinstance(call, DeferredCall) and call.is_numeric:
            try:
                return call.cancel_numeric()
            except Exception:
                return False
        handle = rec.get("job") if isinstance(rec, dict) else None
        jobs = self.jobs
        if handle is None or jobs is None:
            return False
        try:
            return bool(jobs.cancel(handle.id))
        except Exception:
            return False

    def _begin_deferred(self, call_id, name, args, turn, call, *, token, started, intent_id):
        if self.closed or token != self._task_token:
            try:
                call.abort("revoked")
            except Exception:
                pass
            return
        rec = {
            "call_id": call_id, "name": name, "args": args if isinstance(args, dict) else {},
            "turn": turn, "token": token, "started": started, "intent_id": intent_id,
            "call": call, "job": None, "job_id": "", "job_ids": [], "deferred_id": "",
            "mode": "numeric" if call.is_numeric else "job",
            "phase": str(getattr(call.stage, "phase", "") or ""),
            "stop_requested": "", "progress_mark": None, "deadline": None,
        }
        self._deferred = rec
        self._deferred_ids = []
        if self._background_wait_since is None:
            self._background_wait_since = (self._mono(), self._mono_real())
        task = self.task
        if task is not None and task.state in ACTIVE_STATES and task.state != WAITING_BACKGROUND:
            try:
                self._transition(WAITING_BACKGROUND, "等待后台计算")
            except Exception:
                pass
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        if call.is_numeric:
            numeric = call.numeric or {}
            handle = numeric.get("handle")
            rec["deferred_id"] = str(getattr(handle, "task_id", "") or
                                     ("deferred-" + uuid.uuid4().hex[:12]))
            self._deferred_ids.append(rec["deferred_id"])
            timeout = numeric.get("timeout")
            if timeout is None:
                timeout = self.deferred_timeouts.get(name, 60.0)
            if timeout is not None:
                rec["deadline"] = time.monotonic() + max(0.001, float(timeout))
            self._touch_deferred_background(rec, state="running", progress=0.0, note="")
            return
        self._submit_deferred_stage(rec)

    def _submit_deferred_stage(self, rec):
        call = rec.get("call")
        if not isinstance(call, DeferredCall):
            return
        stage = call.stage
        if not isinstance(stage, DeferredStage):
            return
        rec["phase"] = stage.phase
        jobs = self.jobs
        if jobs is None:
            receipt = call.fail("job_runner_unavailable")
            self._finish_deferred(rec, receipt)
            return
        scope = self.scope_ids()
        try:
            handle = jobs.submit(
                stage.fn, kind="agent-" + (stage.kind or str(rec.get("name") or "tool")),
                heavy=stage.heavy, estimate_bytes=stage.estimate_bytes, timeout=stage.timeout,
                session_id=scope["session_id"], task_id=scope["task_id"],
                batch_id=scope["batch_id"])
        except Exception:
            receipt = call.fail("job_runner_unavailable")
            self._finish_deferred(rec, receipt)
            return
        rec["job"] = handle
        rec["job_id"] = handle.id
        rec["job_ids"].append(handle.id)
        if not rec["deferred_id"]:
            rec["deferred_id"] = handle.id
        if handle.id not in self._deferred_ids:
            self._deferred_ids.append(handle.id)
        self._touch_deferred_background(rec, state=handle.state, progress=handle.progress,
                                        note=handle.message)

    def _poll_deferred(self):
        rec = self._deferred
        if not isinstance(rec, dict):
            return False
        call = rec.get("call")
        if not isinstance(call, DeferredCall):
            self._deferred = None
            return False
        if self.closed or rec.get("token") != self._task_token:
            self._cancel_deferred_handle(rec)
            try:
                call.abort("revoked")
            except Exception:
                pass
            self._mark_deferred_background(rec, "cancelled")
            self._deferred = None
            self._background_wait_since = None
            return False
        if call.is_numeric:
            return self._poll_deferred_numeric(rec, call)
        handle = rec.get("job")
        if handle is None:
            return False
        state = str(handle.state)
        progress = float(getattr(handle, "progress", 0.0) or 0.0)
        note = str(getattr(handle, "message", "") or "")
        mark = (state, round(progress, 3), note, rec.get("phase"))
        if mark != rec.get("progress_mark"):
            rec["progress_mark"] = mark
            self._touch_deferred_background(rec, state=state, progress=progress, note=note)
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=False)
        if state not in ("succeeded", "failed", "cancelled", "timed_out"):
            return True
        if state == "timed_out":
            receipt = call.complete_timeout()
            self._finish_deferred(rec, receipt)
            return True
        if state == "cancelled":
            receipt = call.complete_cancel(rec.get("stop_requested") or "cancelled")
            self._finish_deferred(rec, receipt)
            return True
        if state == "failed":
            code = str(getattr(handle, "error_code", "") or "operation_failed")
            if code in ("measurement_limit", "timed_out", "timeout"):
                receipt = call.complete_timeout()
            else:
                receipt = call.fail(code, str(getattr(handle, "error_message", "") or ""))
            self._finish_deferred(rec, receipt)
            return True
        if not handle.delivered:
            jobs = self.jobs
            if jobs is not None:
                try:
                    jobs.drain()
                except Exception:
                    pass
            if not handle.delivered:
                return True
        next_stage, receipt = call.advance(handle.result)
        if next_stage is not None:
            rec["job"] = None
            rec["job_id"] = ""
            rec["progress_mark"] = None
            rec["phase"] = getattr(next_stage, "phase", "")
            self._submit_deferred_stage(rec)
            return True
        self._finish_deferred(rec, receipt)
        return True

    def _poll_deferred_numeric(self, rec, call):
        done, state, progress, message, raw = call.poll_numeric()
        mark = (bool(done), state, round(progress, 3), message, rec.get("phase"))
        if mark != rec.get("progress_mark"):
            rec["progress_mark"] = mark
            self._touch_deferred_background(rec, state=state or "running",
                                            progress=progress, note=message)
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=False)
        if not done:
            if rec.get("stop_requested"):
                receipt = call.complete_cancel(rec.get("stop_requested") or "cancelled")
                self._finish_deferred(rec, receipt)
                return True
            deadline = rec.get("deadline")
            if deadline is not None and time.monotonic() >= deadline:
                receipt = call.complete_timeout()
                self._finish_deferred(rec, receipt)
                return True
            return True
        next_stage, receipt = call.advance(raw)
        if next_stage is not None:
            rec["mode"] = "job"
            rec["job"] = None
            rec["job_id"] = ""
            rec["deadline"] = None
            rec["progress_mark"] = None
            rec["phase"] = getattr(next_stage, "phase", "")
            self._submit_deferred_stage(rec)
            return True
        self._finish_deferred(rec, receipt)
        return True

    def _finish_deferred(self, rec, receipt):
        if not isinstance(receipt, dict):
            receipt = failure("operation_failed")
        if not isinstance(rec, dict) or rec.get("_settled"):
            return receipt
        rec["_settled"] = True
        if self._deferred is rec:
            self._deferred = None
        self._mark_deferred_background(
            rec, "succeeded" if receipt.get("ok") else str(receipt.get("error_code") or "failed"))
        wait_since = self._background_wait_since
        self._background_wait_since = None
        if wait_since is not None:
            elapsed_clock = max(0.0, self._mono() - wait_since[0])
            elapsed_mono = max(0.0, self._mono_real() - wait_since[1])
            if self._segment_started_clock is not None:
                self._segment_started_clock += elapsed_clock
            if self._turn is not None and elapsed_mono:
                try:
                    self._turn.shift(elapsed_mono)
                except Rejected:
                    pass
        call_id = rec.get("call_id")
        name = rec.get("name")
        args = rec.get("args")
        turn = rec.get("turn")
        token = rec.get("token")
        started = rec.get("started")
        intent_id = rec.get("intent_id")
        self._complete_tool_call(call_id, name, args, turn, receipt, token=token,
                                 started=started, intent_id=intent_id)
        task = self.task
        if self.closed or task is None or task.state in FINAL_STATES:
            return
        if self._waiting_background:
            return
        summary = self._tool_summary(name, receipt)
        if task.state == PAUSED:
            self._paused_from = RUNNING
            if self._turn is not None:
                self._close_turn("background")
            self._pending_turn_prompt = summary + " 请核对结果并继续当前任务。"
            self._pending_turn_reset_segment = False
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
            return
        if task.state == WAITING_BACKGROUND:
            try:
                self._transition(RUNNING, "后台计算结束")
            except Exception:
                pass
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)

    def _cancel_deferred_for_stop(self, reason="stopped", *, settle=True, close_turn=False):
        rec = self._deferred
        if not isinstance(rec, dict):
            return False
        call = rec.get("call")
        self._cancel_deferred_handle(rec)
        self._deferred = None
        self._background_wait_since = None
        receipt = failure("cancelled", executed=False, reason=str(reason or "cancelled"))
        if isinstance(call, DeferredCall):
            try:
                raw = call.abort(str(reason or "cancelled"))
                if isinstance(raw, dict):
                    receipt = raw
            except Exception:
                pass
        if settle:
            try:
                self._settle_turn_call(rec.get("turn"),
                                       {"call_id": rec.get("call_id"), "name": rec.get("name"),
                                        "args": rec.get("args")}, receipt)
                self._record_tool(rec.get("name"), rec.get("args"), receipt,
                                  call_id=rec.get("call_id"), summary="已取消")
            except Exception:
                pass
        self._mark_deferred_background(rec, str(receipt.get("error_code") or "cancelled"))
        if close_turn and self._turn is not None:
            self._close_turn("grant_changed")
        return True

    def _abandon_deferred(self, reason="reset"):
        rec = self._deferred
        if not isinstance(rec, dict):
            return False
        call = rec.get("call")
        self._cancel_deferred_handle(rec)
        if isinstance(call, DeferredCall):
            try:
                call.abort(str(reason or "reset"))
            except Exception:
                pass
        self._mark_deferred_background(rec, "cancelled")
        self._deferred = None
        self._background_wait_since = None
        return True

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
        cid = str(card_id)
        self._drop_view_confirm_for_other_card(cid)
        rec = self._open_question
        if not rec or str(rec.get("card_id")) != cid:
            return {"ok": False, "error": "card_stale"}
        if not self._card_scope_ok(cid):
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
        if getattr(self, "_view_confirm", None) is rec:
            self._clear_view_confirm_state()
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
        if self._deferred is not None:
            self._cancel_deferred_for_stop(reason="card_cancelled", settle=True)
            if self.task is not None and self.task.state == WAITING_BACKGROUND:
                try:
                    self._transition(RUNNING, "已取消后台操作")
                except Exception:
                    pass
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
            return True
        cid = str(card_id)
        record = getattr(self, "_view_confirm", None)
        if isinstance(record, dict) and str(record.get("card_id")) == cid:
            if not self._card_scope_ok(cid):
                return False
            return self._resolve_view_confirm(False, via="card_cancelled")
        self._drop_view_confirm_for_other_card(cid)
        if (isinstance(getattr(self, "_conflict_hold", None), dict)
                and str(self._conflict_hold.get("card_id")) == cid):
            if not self._card_scope_ok(cid):
                return False
            action = self._conflict_hold.get("action")
            return self._resolve_conflict_hold(
                "skip" if action == ACTION_PAUSE_ASK else "decline")
        rec = self._permission_cards.get(cid)
        if isinstance(rec, dict):
            if rec.get("status") != "open" or not self._card_scope_ok(cid):
                return False
            return self.decline(cid)
        if self._open_question and str(self._open_question.get("card_id")) == cid:
            if not self._card_scope_ok(cid):
                return False
            self._drop_view_confirm_for_other_card(cid)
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
            if not self._card_scope_ok(cid):
                return False
            self._drop_view_confirm_for_other_card(cid)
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
            if not isinstance(rec, dict) or rec.get("status") != "open" or not self._card_scope_ok(cid):
                return False
            self._drop_view_confirm_for_other_card(cid)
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
        rec = self._restore_choice_cards.get(cid)
        if isinstance(rec, dict) and rec.get("status") == "open":
            if not self._card_scope_ok(cid):
                return False
            self._drop_view_confirm_for_other_card(cid)
            card = dict(rec["card"], status="resolved")
            rec["card"] = card
            rec["status"] = "resolved"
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
        record = getattr(self, "_view_confirm", None)
        is_view = isinstance(record, dict) and str(record.get("card_id")) == cid
        restore_rec = self._restore_choice_cards.get(cid)
        is_restore = restore_rec is not None and restore_rec.get("status") == "open"
        is_path_failure = bool(self._path_failure_card and cid == str(self._path_failure_card))
        open_choice = self._open_choice
        is_open_choice = bool(open_choice and str(open_choice.get("card_id")) == cid)
        is_conflict = (isinstance(getattr(self, "_conflict_hold", None), dict)
                       and str(self._conflict_hold.get("card_id")) == cid)
        self._drop_view_confirm_for_other_card(cid, text=text)
        if not (is_view or is_restore or is_path_failure or is_open_choice or is_conflict):
            return False
        if not self._card_scope_ok(cid):
            return False
        if is_view:
            chosen = str(option or "").strip()
            return self._resolve_view_confirm(chosen in ("switch", "切过去"),
                                              via="card", text=text)
        if is_conflict:
            return self._resolve_conflict_hold(option or text, text=text)
        # Restore-difference card.
        rec = restore_rec
        if is_restore:
            if option not in ("rebind", "redo_missing", "end") and not text:
                self._notice("请选择一个选项，或填写你的做法。", "invalid_answer")
                return False
            card = dict(rec["card"], status="resolved",
                        choice={"option": option or None, "text": text})
            rec["card"] = card
            rec["status"] = "resolved"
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
        if is_path_failure:
            rec = self._choice_cards.get(cid)
            if not rec or rec.get("status") != "open":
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
        rec = open_choice
        if not rec or str(rec.get("card_id")) != cid:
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
        cid = str(card_id)
        self._drop_view_confirm_for_other_card(cid)
        rec = self._open_plan
        if not rec or str(rec.get("card_id")) != cid:
            return False
        if not self._card_scope_ok(cid):
            return False
        try:
            given_version = int(version)
        except (TypeError, ValueError):
            given_version = -1
        if given_version != int(rec.get("version") or 0):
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
        self._drop_view_confirm_for_other_card(cid)
        rec = self._skill_cards.get(cid)
        if not rec:
            return False
        card = rec["card"]
        if str(card.get("status") or "open") != "open":
            return False
        if not self._card_scope_ok(cid, allow_final=True):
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
            self._notice("无法保存 Skill，请检查名称、简介和执行说明后重试。", str(code)[:64])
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
            self._stamp_card_meta(card)
            self._plugin_records[card_id] = rec
            self._cards[card_id] = card
            entry["card"] = card
            if emit:
                self._emit({"type": "card", "card": card})

    def plugin_action(self, card_id, action):
        if self.closed:
            return False
        cid = str(card_id)
        self._drop_view_confirm_for_other_card(cid)
        if not self._plugin_card_scope_ok(cid):
            return {"ok": False, "error": "card_stale"}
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
            code = str(result.get("error_code") or "operation_failed")
            message = str(result.get("message") or "").strip()
            self._notice(message[:200] if message else "插件操作未完成，请稍后重试或查看操作记录。",
                         code[:64])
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
        token = self._task_token
        cancelled = lambda: self.closed or self._cancel_event.is_set() or self._task_token != token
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
        if SEGMENT_SECONDS is None or SEGMENT_SECONDS <= 0:
            return False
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
        if self._waiting_background or self._deferred is not None:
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
        self._sync_target_guards(grant)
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
        directives = [str(item) for item in self._pending_intent_directives if str(item).strip()]
        directive_text = "\n\n".join(directives)
        try:
            from bandscope.agent.prompts import compose
            task_view = self.task.to_dict()
            if isinstance(task_view.get("goal"), str) and len(task_view["goal"]) > 400:
                task_view["goal"] = task_view["goal"][:400] + "…"
            instruction = compose(work_mode, builtin, skills=list(self.task.skills or []),
                                  task=task_view, tool_names=list(tools.keys()),
                                  oneshot=self._oneshot_enabled, chat_only=chat_only,
                                  project=self._project_summary(),
                                  user_messages=self._prompt_user_messages(),
                                  target_binding=(self._binding.prompt_dict()
                                                  if self._binding is not None else None))
        except Exception:
            instruction = None
        if directive_text and isinstance(instruction, str):
            instruction = instruction + "\n\n" + directive_text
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
                                      "已达到本会话用量上限，已保留进度；提高上限后可从断点继续。")
                return False
        if SEGMENT_SECONDS is None or SEGMENT_SECONDS <= 0:
            remaining = 0
            if reset_segment or self._segment_started_clock is None:
                self._segment_started_clock = self._mono()
                if reset_segment:
                    try:
                        self.task.segments = int(self.task.segments or 0) + 1
                    except (TypeError, ValueError):
                        self.task.segments = 1
                    if isinstance(self.task.usage, dict):
                        self.task.usage["segments"] = self.task.segments
                self._segment_start_task = TaskRecord.from_dict(self.task.to_dict())
        elif reset_segment or self._segment_started_clock is None:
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
        if directives:
            if not (isinstance(instruction, str) and directive_text in instruction):
                messages = getattr(turn, "messages", None)
                if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                    messages[0]["content"] = (str(messages[0].get("content") or "")
                                              + "\n\n" + directive_text)
            del self._pending_intent_directives[:len(directives)]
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

    def _inject_pending_directives(self, turn=None):
        if not self._pending_intent_directives:
            return
        text = "\n\n".join(str(item) for item in self._pending_intent_directives if str(item).strip())
        self._pending_intent_directives = []
        if not text or turn is None:
            return
        messages = getattr(turn, "messages", None)
        if (isinstance(messages, list) and messages and isinstance(messages[0], dict)
                and messages[0].get("role") == "system"):
            content = str(messages[0].get("content") or "")
            if text not in content:
                messages[0]["content"] = content + "\n\n" + text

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
                return "已达到本会话用量上限"
        return ""

    def _start_request_worker(self):
        if self._turn is None or self.task is None:
            return
        reason = self._limit_reason()
        if reason:
            self._pause_for_limit("budget_exceeded", reason + "，已保留进度；提高上限后可从断点继续。")
            return
        turn = self._turn
        self._inject_pending_directives(turn)
        self._need_request = False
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
        if (req["token"] != self._task_token or self.closed
                or (self.task is not None and self.task.state in FINAL_STATES)):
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
        self._new_batch()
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
        forced = policy.forced(op_class)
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

    def _pause_for_binding_change(self, question, keys):
        task = self.task
        if task is None or task.state in FINAL_STATES:
            self._notice(question, "target_changed")
            return
        if self._wait_started is not None:
            self._leave_wait()
        self._close_turn("target_changed")
        self._paused_from = RUNNING
        self._resume_prompt = ("用户已确认按新的状态继续；请重新核对当前绑定页面后继续未完成的任务，"
                               "不要改用其他页面，不要重复已完成的步骤。")
        if task.state != PAUSED:
            self._transition(PAUSED, "处理对象发生变化，等待用户确认")
        if self._goal_card_id:
            self._update_goal_card()
        self._notice(question, "target_changed")
        self._save_session(emit=True)

    def _binding_call_guard(self, name, args, grant):
        binding = self._binding
        if binding is None or not isinstance(name, str) or (
                name not in PAGE_TOOLS and name != "run_oneshot_code"):
            return None
        args = args if isinstance(args, dict) else {}
        sid, pid = args.get("source_id"), args.get("page_id")
        if name == "run_oneshot_code":
            targets_bound = True
        elif pid is None and sid is None:
            targets_bound = True
        elif isinstance(sid, str) and isinstance(pid, str):
            targets_bound = binding.matches(sid, pid)
        elif pid is not None and sid is None:
            targets_bound = str(pid) == binding.page_id
        else:
            targets_bound = False
        if not targets_bound:
            return None
        reason = invalid_reason(self.window, set(self.selected_sources), binding)
        if reason:
            message = lost_notice(binding.sample_alias, binding.page_title, reason)
            return failure("target_invalid", executed=False, reason=reason, requires_user=True,
                           message=message, hint=message,
                           next_action="处理对象已经失效：请立即停下并告诉用户原因，不要改用其他页面。")
        try:
            _target, page = grant.describe_state(binding.source_id, binding.page_id)
        except Exception:
            reason = invalid_reason(self.window, set(self.selected_sources), binding) or "page_deleted"
            message = lost_notice(binding.sample_alias, binding.page_title, reason)
            return failure("target_invalid", executed=False, reason=reason, requires_user=True,
                           message=message, hint=message,
                           next_action="处理对象已经失效：请立即停下并告诉用户原因，不要改用其他页面。")
        if page.get("revision") != binding.revision:
            try:
                self._refresh_binding_after_change()
            except Exception:
                pass
        return None

    # ------------------------------------------------------------------ conflict coordination

    def _is_foreground(self):
        return bool(getattr(self, "_viewed", True))

    def set_viewed(self, viewed):
        self._viewed = bool(viewed)
        grant = getattr(self, "_grant", None)
        if grant is not None:
            try:
                grant.session_foreground = self._viewed
            except Exception:
                pass
        return self._viewed

    def _session_id(self):
        sid = getattr(self, "bound_session_id", None)
        if not sid:
            session = getattr(self, "session", None)
            sid = getattr(session, "id", "") if session is not None else ""
        return str(sid or "")

    def _conflict_coordinator(self):
        if self.conflicts is None:
            self.conflicts = ConflictCoordinator()
            self._conflict_owned = True
            sid = self._session_id()
            if sid:
                self.conflicts.register_session(sid)
        return self.conflicts

    def _display_digest(self, source_id, page_id):
        try:
            return display_digest(self.window, source_id, page_id)
        except Exception:
            return ""

    def _sync_conflict_display(self, page_id, digest):
        coord = self._conflict_coordinator()
        pid, value = str(page_id or ""), str(digest or "")
        if not pid or not value:
            return
        stored = None
        page_display = getattr(coord, "_page_display", None)
        if isinstance(page_display, dict):
            stored = page_display.get(pid)
        if not (isinstance(stored, tuple) and stored and str(stored[0]) == value):
            try:
                coord.note_display_state(pid, value, "user")
            except Exception:
                pass

    def _conflict_task_start(self, binding):
        coord = self._conflict_coordinator()
        sid = self._session_id()
        if not sid:
            return
        try:
            coord.register_session(sid)
        except Exception:
            pass
        if binding is not None:
            digest = self._display_digest(binding.source_id, binding.page_id)
            if digest:
                self._sync_conflict_display(binding.page_id, digest)
        try:
            coord.note_task_start(sid, self._task_identifier(), binding)
            self._conflict_task_key = (sid, self._task_identifier())
        except Exception:
            pass

    def _note_conflict_task_end(self):
        key = getattr(self, "_conflict_task_key", None)
        if not key:
            return False
        self._conflict_task_key = None
        coord = getattr(self, "conflicts", None)
        if coord is None:
            return False
        sid, tid = key
        result = False
        try:
            result = coord.note_task_end(sid, tid)
        except Exception:
            result = False
        claims = getattr(coord, "_bandscope_forced_data_claims", None)
        if isinstance(claims, dict):
            for ckey in [item for item in list(claims)
                         if isinstance(item, tuple) and len(item) == 3
                         and item[0] == sid and item[1] == tid]:
                claims.pop(ckey, None)
        return result

    @staticmethod
    def _conflict_canonical(value):
        try:
            from bandscope.app.agent_conflicts import _canonical
            return _canonical(value)
        except Exception:
            return ("other", repr(value))

    def _conflict_operations(self, grant, name, args, context):
        fn = getattr(grant, "conflict_operations", None)
        if not callable(fn):
            return []
        sid = self._session_id()
        if not sid:
            return []
        try:
            return list(fn(name, args if isinstance(args, dict) else {},
                           session_id=sid, task_id=self._task_identifier(),
                           batch_id=self._batch_id or "",
                           destination=(context or {}).get("destination")) or [])
        except Rejected:
            raise
        except Exception:
            return []

    def _record_forced_data_claim(self, op):
        if op.effect != EFFECT_DATA or not op.shared_key:
            return
        coord = self._conflict_coordinator()
        claims = getattr(coord, "_bandscope_forced_data_claims", None)
        if not isinstance(claims, dict):
            claims = {}
            try:
                setattr(coord, "_bandscope_forced_data_claims", claims)
            except Exception:
                return
        claims[(op.session_id, op.task_id, op.shared_key)] = self._conflict_canonical(op.payload)

    def _conflict_decide(self, coord, op):
        if op.effect == EFFECT_DATA and op.shared_key:
            claims = getattr(coord, "_bandscope_forced_data_claims", None)
            payload = self._conflict_canonical(op.payload)
            if isinstance(claims, dict):
                own = claims.get((op.session_id, op.task_id, op.shared_key))
                if own is not None and own == payload:
                    return Decision(ACTION_ALLOW, REASON_DATA_SAME_PARAMS, "", "")
                for key, value in list(claims.items()):
                    if (isinstance(key, tuple) and len(key) == 3
                            and key[2] == op.shared_key
                            and (key[0], key[1]) != (op.session_id, op.task_id)
                            and value != payload):
                        return Decision(
                            ACTION_PAUSE_ASK, REASON_DATA_DIFFERENT_PARAMS,
                            "另一个会话也在这份数据上应用了不同的设置。为了不悄悄改掉对方的结果，这一步先暂停。你想怎么处理？",
                            "只暂停这一步，向用户说明另一项任务正在对同一份数据使用不同设置，问用户选择哪一种；"
                            "未得到答复前不要改动这份数据，其他不冲突的步骤可以继续。")
        decision = coord.decide(op)
        if (op.effect == EFFECT_DISPLAY and decision.action == ACTION_FORK
                and decision.reason == REASON_DISPLAY_CHANGED_SINCE_SEEN
                and isinstance(op.page_id, str) and op.page_id):
            payload = self._conflict_canonical(op.payload)
            try:
                for task in list(getattr(coord, "_tasks", {}).values()):
                    if task.session_id == op.session_id:
                        continue
                    written = getattr(task, "display_writes", {}).get(op.page_id)
                    if written is not None and written == payload:
                        return Decision(
                            ACTION_ALLOW, REASON_DISPLAY_SAME_VALUE,
                            "另一个会话要改成的显示效果相同，可以直接应用。",
                            "继续应用这次显示调整。")
            except Exception:
                pass
        if op.effect == EFFECT_PLUGIN_TRIAL and decision.action == ACTION_ALLOW:
            occupied = self._conflict_trial_occupancy(coord, op)
            if occupied is not None:
                return occupied
        return decision

    def _conflict_trial_occupancy(self, coord, op):
        host = self._project_host_instance()
        query = getattr(host, "trial_occupancy", None) if host is not None else None
        if not callable(query):
            return None
        try:
            occupancy = query(op.shared_key) or {}
        except Exception:
            return None
        owners = getattr(coord, "_bandscope_trial_owners", None)
        if not isinstance(occupancy, dict) or not occupancy.get("running"):
            if isinstance(owners, dict):
                owners.pop(op.shared_key, None)
            return None
        if not isinstance(owners, dict):
            return None
        owner = owners.get(op.shared_key)
        if not isinstance(owner, dict) or owner.get("session_id") in (None, "", op.session_id):
            return None
        requested = ""
        try:
            info = host.store.get(op.shared_key)
            requested = str(getattr(info, "digest", "") or "")
        except Exception:
            requested = ""
        active_digest = str(occupancy.get("digest") or "")
        if requested and active_digest and requested == active_digest:
            return None
        return Decision(
            ACTION_ASK, REASON_PLUGIN_TRIAL_CONFLICT,
            "另一个会话正在试用这个插件。要替换正在试用的版本，需要先问你。",
            "先暂停这次试用并询问用户，是否结束另一处试用后再继续；不要替换正在使用的插件版本，"
            "也不要用旧按钮操作新实例。")

    def _remember_trial_owner(self, project_id):
        host = self._project_host_instance()
        query = getattr(host, "trial_occupancy", None) if host is not None else None
        if not callable(query):
            return
        try:
            occupancy = query(project_id) or {}
        except Exception:
            return
        coord = self._conflict_coordinator()
        owners = getattr(coord, "_bandscope_trial_owners", None)
        if not isinstance(owners, dict):
            owners = {}
            try:
                setattr(coord, "_bandscope_trial_owners", owners)
            except Exception:
                return
        if isinstance(occupancy, dict) and occupancy.get("running"):
            owners[str(project_id)] = {
                "session_id": self._session_id(),
                "version": str(occupancy.get("version") or ""),
                "digest": str(occupancy.get("digest") or ""),
            }
        else:
            owners.pop(str(project_id), None)

    def _export_auto_name(self, name, args):
        args = args if isinstance(args, dict) else {}
        filename = str(args.get("filename") or "").strip()
        if not filename:
            return True
        texts = []
        try:
            latest = self._latest_user_text()
            if latest:
                texts.append(str(latest))
        except Exception:
            pass
        task = self.task
        if task is not None and getattr(task, "goal", ""):
            texts.append(str(task.goal))
        stem = os.path.splitext(filename)[0].strip().casefold()
        verbs = ("保存为", "存为", "命名为", "命名成", "文件名用", "文件名是", "文件名改为",
                 "导出为", "导出成", "叫")
        verbs = verbs + ("保存成", "存成", "取名为", "名字叫", "文件名设为")
        cues = ("自动起名", "自动命名", "自动取名", "自动取名字", "自动生成名字", "自动生成名称",
                "自动生成文件名", "文件名自动生成", "文件名自动", "自动决定文件名",
                "随便起名", "随便命名", "你来起名", "你来命名", "你起名", "你命名",
                "帮我起名", "帮我命名", "由你起名", "由你命名", "自己起名", "自己命名",
                "你定文件名", "名字你定", "文件名你定", "名字由你", "文件名由你",
                "你看着起名", "你看着命名", "自动导出", "自动保存",
                "auto-name", "autoname", "auto name")
        explicit = False
        auto_cue = False
        for text in texts:
            low = str(text or "").casefold()
            compact = low.replace(" ", "").replace("　", "")
            if filename.casefold() in low:
                explicit = True
            if len(stem) >= 2 and any((verb + stem) in compact for verb in verbs):
                explicit = True
            if any(cue in compact for cue in cues):
                auto_cue = True
        if explicit:
            return False
        return auto_cue

    def _conflict_gate(self, grant, name, args, context):
        """AgentSession 在执行副作用前调用：返回 None 放行，或返回指令/回执。"""
        call_id = str(getattr(self, "_conflict_active_call_id", "") or "")
        override = getattr(self, "_conflict_override", None)
        if isinstance(override, dict) and override.get("call_id") == call_id \
                and override.get("name") == name:
            self._conflict_override = None
            if override.get("action") == ACTION_PAUSE_ASK:
                for op in self._conflict_operations(grant, name, args, context):
                    self._record_forced_data_claim(op)
            return None
        operations = self._conflict_operations(grant, name, args, context)
        if not operations:
            return None
        coord = self._conflict_coordinator()
        for op in operations:
            if op.effect == EFFECT_DISPLAY and op.page_id and op.display_digest:
                self._sync_conflict_display(op.page_id, op.display_digest)
        decisions = []
        for op in operations:
            decision = self._conflict_decide(coord, op)
            decisions.append((op, decision))
        for op, decision in decisions:
            if decision.reason in (REASON_TASK_STOPPED, REASON_SESSION_CLOSED):
                code = "task_stopped" if decision.reason == REASON_TASK_STOPPED else "session_closed"
                return {"receipt": failure(
                    code, executed=False, reason=decision.reason,
                    message=decision.message or "这一步不会执行。", hint=decision.message,
                    next_action=decision.next_action or "停止这次操作，不要改动任何内容。")}
            if decision.action in (ACTION_PAUSE_ASK, ACTION_ASK):
                return {"receipt": failure(
                    "conflict_hold", executed=False, requires_user=True,
                    message=decision.message or "这一步与其他会话有冲突，需要你确认。",
                    hint=decision.message, next_action=decision.next_action,
                    conflict_action=decision.action, conflict_reason=decision.reason)}
        working_args = dict(args) if isinstance(args, dict) else args
        changed = False
        meta = self._conflict_call_meta.setdefault(call_id, {}) if call_id else {}
        for op, decision in decisions:
            if decision.action == ACTION_FORK:
                outcome = self._conflict_fork_display(grant, op, name, working_args)
                if isinstance(outcome, dict) and outcome.get("receipt") is not None:
                    receipt = outcome["receipt"]
                    if not receipt.get("ok"):
                        return {"receipt": receipt}
                    if call_id and isinstance(outcome.get("meta"), dict):
                        meta.update(outcome["meta"])
                    new_args = outcome.get("args")
                    return {"receipt": receipt,
                            "args": new_args if isinstance(new_args, dict) else working_args}
                continue
            if decision.action == ACTION_FORK_DRAFT:
                outcome = self._conflict_fork_draft(grant, op, name, working_args)
                if not outcome.get("ok"):
                    return {"receipt": outcome}
                working_args = outcome["args"]
                changed = True
                meta.update(outcome.get("meta") or {})
                continue
            if decision.action == ACTION_RENAME:
                outcome = self._conflict_rename(working_args, op, decision)
                if not outcome.get("ok"):
                    return {"receipt": outcome}
                working_args = outcome["args"]
                changed = True
                meta.update(outcome.get("meta") or {})
                continue
        if changed or meta:
            result = {}
            if changed:
                result["args"] = working_args
            return result or None
        return None

    def _conflict_rename(self, working_args, op, decision):
        new_path = str(decision.new_name or "")
        if not new_path:
            return failure("operation_failed", executed=False)
        new_name = os.path.basename(new_path)
        if not new_name:
            return failure("operation_failed", executed=False)
        args = dict(working_args)
        meta = {}
        if isinstance(args.get("outputs"), list) and op.shared_key:
            directory = self._directory_path()
            target_norm = os.path.normcase(os.path.normpath(str(op.shared_key)))
            found = False
            outputs = []
            old_name = ""
            for item in args["outputs"]:
                if isinstance(item, dict) and isinstance(item.get("filename"), str):
                    candidate = str(directory / item["filename"]) if directory is not None else ""
                    if candidate and os.path.normcase(os.path.normpath(candidate)) == target_norm:
                        old_name = item["filename"]
                        item = dict(item, filename=new_name)
                        found = True
                outputs.append(item)
            if found:
                args["outputs"] = outputs
                meta["renamed_from"] = old_name
                meta["renamed_to"] = new_name
                self._notice(decision.message or ("「" + old_name + "」已被占用，已另存为「" + new_name + "」。"),
                             "conflict_renamed")
                return {"ok": True, "args": args, "meta": meta}
        old_name = str(args.get("filename") or os.path.basename(str(op.shared_key or "")))
        args["filename"] = new_name
        meta["renamed_from"] = old_name
        meta["renamed_to"] = new_name
        self._notice(decision.message or ("「" + old_name + "」已被占用，已另存为「" + new_name + "」。"),
                     "conflict_renamed")
        return {"ok": True, "args": args, "meta": meta}

    def _conflict_fork_draft(self, grant, op, name, working_args):
        old_id = str(op.shared_key or working_args.get("project_id") or "")
        host = self._project_host_instance()
        fn = getattr(host, "fork_draft", None)
        if not callable(fn):
            return failure(
                "draft_unavailable", executed=False,
                message="另一个会话也在处理这个插件，但当前窗口无法另存独立草稿；这一步没有执行。",
                hint="这一步没有执行。",
                next_action="请等另一个会话完成后再修改这个工程。")
        try:
            receipt = fn(old_id, path=str(working_args.get("path") or ""),
                         baseline=working_args.get("baseline"), tool=name)
        except Exception:
            receipt = None
        if not isinstance(receipt, dict) or not receipt.get("ok"):
            if isinstance(receipt, dict):
                out = dict(receipt)
                out.setdefault("ok", False)
                out.setdefault("executed", False)
                out["message"] = "另存独立草稿失败，这一步没有执行。" + str(out.get("message") or "")
                return out
            return failure("draft_failed", executed=False,
                           message="另存独立草稿失败，这一步没有执行。",
                           next_action="请稍后再试，或等另一个会话完成。")
        new_id = str(receipt.get("project_id") or "")
        if not new_id:
            return failure("draft_failed", executed=False,
                           message="另存独立草稿失败，这一步没有执行。")
        args = dict(working_args, project_id=new_id)
        if "baseline" in args or name == "write_project_file":
            baseline = receipt.get("baseline")
            args["baseline"] = baseline if baseline is not None else args.get("baseline", "")
        try:
            self.set_project(new_id, validate=False)
        except Exception:
            self.project_id = new_id
            if self.session is not None:
                self.session.project_id = new_id
        draft_name = str(receipt.get("name") or new_id)
        self._notice(
            "另一个会话也在处理这个插件。为避免覆盖对方的修改，已把这次修改另存为独立草稿「"
            + draft_name + "」，原工程保持不变。", "conflict_draft")
        return {"ok": True, "args": args,
                "meta": {"draft_project_id": new_id, "source_project_id": old_id, "draft": True,
                         "summary": "已另存为独立草稿「" + draft_name + "」。"}}

    def _discard_fork_page(self, source_id, page_id):
        try:
            manager = getattr(self.window, "source_manager", None)
            ws = getattr(self.window, "left_workspace", None)
            if ws is not None and getattr(manager, "active_id", None) == source_id \
                    and callable(getattr(ws, "delete_page", None)):
                ws.delete_page(page_id)
            elif manager is not None and ws is not None:
                session = manager.get(source_id)
                state = getattr(session, "state", None) if session is not None else None
                workspace = state.get("workspace") if isinstance(state, dict) else None
                if isinstance(workspace, dict):
                    workspace["pages"] = [spec for spec in (workspace.get("pages") or [])
                                          if str(getattr(spec, "page_id", "")) != str(page_id)]
                    order = workspace.get("order")
                    if isinstance(order, list) and page_id in order:
                        order.remove(page_id)
                register = getattr(manager, "unregister_page", None)
                if callable(register):
                    register(source_id, page_id)
            boxes = getattr(getattr(self.window, "selection_controller", None),
                            "page_selections", None)
            if boxes is not None and callable(getattr(boxes, "clear_page", None)):
                boxes.clear_page(page_id)
        except Exception:
            pass

    def _conflict_update_task_after_fork(self, op, fork_pid, fork_title, digest):
        try:
            coord = self._conflict_coordinator()
            task = getattr(coord, "_tasks", {}).get((op.session_id, op.task_id))
            if task is None:
                return
            task.page_id = fork_pid
            if fork_title:
                task.page_label = fork_title
            if op.source_id:
                task.source_id = op.source_id
            if digest:
                task.display_seen[fork_pid] = digest
            if op.payload is not None:
                task.display_writes[fork_pid] = self._conflict_canonical(op.payload)
            labels = getattr(coord, "_page_labels", None)
            if isinstance(labels, dict) and fork_pid and fork_title:
                labels[fork_pid] = fork_title
        except Exception:
            pass

    def _conflict_fork_display(self, grant, op, name, args):
        source_id = op.source_id or (self._binding.source_id if self._binding is not None else "")
        page_id = op.page_id or (self._binding.page_id if self._binding is not None else "")
        if name != "operate_control" or op.effect != EFFECT_DISPLAY or not page_id:
            return {"receipt": failure(
                "conflict_fork_unsupported", executed=False,
                message="这一步与其他会话冲突，暂时无法分开处理，原页面保持不变。",
                hint="这一步没有执行。",
                next_action="请等另一个会话完成后再试。")}
        control_id = str(args.get("control_id") or "")
        try:
            from bandscope.app.agent_workspace import fork_page
            from bandscope.app.agent_controls import apply_control_to_spec
            forked = fork_page(self.window, source_id, page_id)
            fork_pid, fork_spec, fork_title = forked["page_id"], forked["spec"], forked["title"]
            final_value = apply_control_to_spec(self.window, fork_spec, control_id, args.get("value"))
        except Rejected as exc:
            fork_pid = locals().get("fork_pid")
            if fork_pid:
                self._discard_fork_page(source_id, fork_pid)
            return {"receipt": failure(
                exc.code or "invalid_value", executed=False,
                message="生成独立页面后无法应用这次调整，原页面保持不变。",
                hint="这一步没有执行。", next_action="请核对控件取值后再试。")}
        except Exception:
            fork_pid = locals().get("fork_pid")
            if fork_pid:
                self._discard_fork_page(source_id, fork_pid)
            return {"receipt": failure(
                "operation_failed", executed=False,
                message="生成独立页面时出错，这一步没有执行，原页面保持不变。",
                hint="这一步没有执行。", next_action="请稍后再试。")}
        old_binding = self._binding
        new_created = set(getattr(old_binding, "created_pages", ()) or ()) \
            if old_binding is not None else set()
        new_created.add((source_id, fork_pid))
        digest = self._display_digest(source_id, fork_pid)
        if old_binding is not None:
            try:
                new_binding = replace(old_binding, page_id=fork_pid, page_title=fork_title,
                                      created_pages=new_created)
                try:
                    _target, page = grant.describe_state(source_id, fork_pid)
                    new_binding = replace(
                        new_binding,
                        revision=str(page.get("revision") or new_binding.revision),
                        selection_ids=tuple(str(item) for item in (page.get("selection_ids") or ())),
                        time_interval=dict(page.get("time_interval") or {}),
                        frame_indices=(tuple(int(item) for item in (page.get("frame_indices") or ()))
                                       if isinstance(page.get("frame_indices"), (list, tuple))
                                       else new_binding.frame_indices))
                except Exception:
                    pass
                self._binding = new_binding
                grant.binding = new_binding
                self._pending_binding_revision = None
            except Exception:
                pass
        if digest:
            try:
                self._conflict_coordinator().note_display_state(
                    fork_pid, digest, self._session_id())
            except Exception:
                pass
        self._conflict_update_task_after_fork(op, fork_pid, fork_title, digest)
        notice = ("另一个会话也在处理这张图，已为这次调整单独生成一个独立页面「"
                  + str(fork_title) + "」，原页面保持不变。")
        self._notice(notice, "conflict_forked", result_page_id=fork_pid,
                     result_title=str(fork_title))
        revision = str(getattr(self._binding, "revision", "") or "")
        receipt = {
            "ok": True, "summary": "已操作 " + control_id + "（独立页面）",
            "source_id": source_id, "page_id": fork_pid, "control_id": control_id,
            "value": final_value, "forked": True, "fork_page_id": fork_pid,
            "fork_title": fork_title, "original_page_id": page_id, "revision": revision,
        }
        meta = {"fork_page_id": fork_pid, "fork_title": fork_title,
                "original_page_id": page_id, "forked": True}
        return {"receipt": receipt, "args": dict(args, source_id=source_id, page_id=fork_pid),
                "meta": meta}

    def _open_conflict_card(self, call_id, name, args, turn, result):
        if self.task is None or self.task.state in FINAL_STATES:
            return None
        action = str(result.get("conflict_action") or ACTION_ASK)
        reason = str(result.get("conflict_reason") or "")
        message = str(result.get("message") or "这一步与其他会话有冲突，需要你确认。")
        card_id = "conflict-" + uuid.uuid4().hex[:10]
        if action == ACTION_PAUSE_ASK:
            context = "这一步尚未执行。可以等另一个会话完成，或仍然应用（会改变对方看到的数据），也可以跳过这一步。"
            options = [
                {"id": "wait", "label": "等待另一个会话完成",
                 "reason": "等对方结束后再重新判断这一步。", "recommended": True,
                 "enabled": True, "disabled_reason": ""},
                {"id": "apply", "label": "仍然应用",
                 "reason": "立即应用这组设置，会改变对方看到的数据。", "recommended": False,
                 "enabled": True, "disabled_reason": ""},
                {"id": "skip", "label": "跳过这一步",
                 "reason": "不执行这一步，继续其余步骤。", "recommended": False,
                 "enabled": True, "disabled_reason": ""},
            ]
        else:
            context = "这一步尚未执行。请确认是否继续；拒绝时不会执行、覆盖或替换任何内容。"
            options = [
                {"id": "apply", "label": "继续",
                 "reason": "按这次请求继续执行。", "recommended": False,
                 "enabled": True, "disabled_reason": ""},
                {"id": "decline", "label": "不执行",
                 "reason": "拒绝这一步，不覆盖、不替换任何内容。", "recommended": True,
                 "enabled": True, "disabled_reason": ""},
            ]
        card = {"kind": "choice", "id": card_id, "status": "open", "prompt": message,
                "context": context, "options": options, "allow_text": False}
        call = {"call_id": call_id, "name": name, "args": dict(args or {})}
        rec = {"card_id": card_id, "card": card, "kind": "conflict", "status": "open",
               "call": call, "turn": turn, "action": action, "reason": reason,
               "message": message}
        self._conflict_hold = rec
        self._choice_cards[card_id] = rec
        self._open_choice = rec
        self._awaiting = rec
        self._emit_card(card)
        if self.task is not None and self.task.state in ACTIVE_STATES:
            self._transition(WAITING_ANSWER, "等待用户决定冲突处理")
        self._enter_wait()
        if self._goal_card_id:
            self._update_goal_card()
        self._emit_state()
        self._save_session(emit=False)
        return rec

    def _conflict_option_from_text(self, text, action):
        compact = str(text or "").strip().replace(" ", "").replace("　", "")
        if not compact:
            return ""
        if action == ACTION_PAUSE_ASK:
            if any(word in compact for word in ("等待", "等对方", "等另一个", "稍后", "等它结束", "等一会儿")):
                return "wait"
            if any(word in compact for word in ("仍然应用", "继续应用", "还是应用", "照样应用",
                                                "仍然继续", "强行", "还是改", "仍要")):
                return "apply"
            if any(word in compact for word in ("跳过", "不执行", "放弃这步", "略过", "不用了",
                                                "拒绝", "取消", "算了", "不要")):
                return "skip"
            return ""
        if any(word in compact for word in ("拒绝", "不执行", "取消", "算了", "不要",
                                            "不同意", "跳过", "放弃", "不继续")):
            return "decline"
        if any(word in compact for word in ("继续", "同意", "确认", "仍然", "可以", "执行",
                                            "应用", "好的", "好")):
            return "apply"
        return ""

    def _resolve_conflict_hold(self, option, text=""):
        rec = self._conflict_hold
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return False
        raw = str(option or "").strip()
        action = str(rec.get("action") or ACTION_ASK)
        wait_aliases = {"wait", "等待", "等待另一个会话完成", "等对方完成", "等对方", "稍后"}
        apply_aliases = {"apply", "仍然应用", "继续", "继续应用", "还是应用", "仍然继续", "同意"}
        skip_aliases = {"skip", "跳过", "跳过这一步"}
        decline_aliases = {"decline", "不执行", "拒绝", "取消"}
        if action == ACTION_PAUSE_ASK:
            if raw in wait_aliases or raw == "等待另一个会话完成":
                choice = "wait"
            elif raw in apply_aliases:
                choice = "apply"
            elif raw in skip_aliases or raw in decline_aliases:
                choice = "skip"
            else:
                choice = self._conflict_option_from_text(raw or text, action) or ""
        else:
            if raw in apply_aliases:
                choice = "apply"
            elif raw in decline_aliases or raw in skip_aliases:
                choice = "decline"
            else:
                choice = self._conflict_option_from_text(raw or text, action) or ""
        if choice not in ("wait", "apply", "skip", "decline"):
            self._notice("请选择一个有效选项。", "invalid_answer")
            return False
        card = dict(rec.get("card") or {}, status="resolved",
                    choice={"option": choice, "text": str(text or "")[:200]})
        rec["card"] = card
        rec["status"] = "resolved"
        self._emit_card(card)
        card_id = str(rec.get("card_id") or "")
        self._choice_cards.pop(card_id, None)
        self._conflict_hold = None
        if getattr(self, "_open_choice", None) is rec:
            self._open_choice = None
        if getattr(self, "_awaiting", None) is rec:
            self._awaiting = None
        self._leave_wait()
        call = rec.get("call") or {}
        turn = rec.get("turn")
        task = self.task
        if choice == "wait":
            if task is not None and task.state == WAITING_ANSWER:
                try:
                    self._transition(WAITING_BACKGROUND, "等待另一个会话完成")
                except Exception:
                    pass
            self._conflict_wait = {"call": call, "turn": turn, "card_id": card_id,
                                   "created": _now()}
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=True)
            return True
        if choice == "apply":
            if task is not None and task.state == WAITING_ANSWER:
                try:
                    self._transition(RUNNING, "按你的选择继续")
                except Exception:
                    pass
            override = {"call_id": call.get("call_id"), "name": call.get("name"),
                        "args": dict(call.get("args") or {}), "action": action}
            self._conflict_override = override
            if self._goal_card_id:
                self._update_goal_card()
            self._save_session(emit=False)
            if call.get("name"):
                try:
                    self._execute_tool_call(call.get("call_id"), call.get("name"),
                                            dict(call.get("args") or {}), turn)
                finally:
                    if self._conflict_override is override:
                        self._conflict_override = None
            self._save_session(emit=True)
            return True
        if choice == "skip":
            receipt = failure("skipped", executed=False,
                              message="已跳过这一步，其他步骤继续。", hint="已跳过这一步。",
                              next_action="这一步已跳过；请继续剩余步骤，不要重复这一步。")
            summary = "已跳过冲突步骤"
        else:
            receipt = failure("declined", executed=False,
                              message=str(rec.get("message") or "已拒绝这一步，不会执行。"),
                              hint="已拒绝这一步。",
                              next_action="用户拒绝执行这一步；不要覆盖、替换或重复该操作，请说明并继续可做的部分。")
            summary = "已拒绝"
        if turn is not None and call:
            self._settle_turn_call(turn, call, receipt)
        if call:
            self._record_tool(call.get("name") or "", call.get("args") or {}, receipt,
                              call_id=call.get("call_id") or "", summary=summary)
        if task is not None and task.state == WAITING_ANSWER:
            try:
                self._transition(RUNNING, "已处理冲突步骤")
            except Exception:
                pass
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=True)
        return True

    def _poll_conflict_wait(self):
        rec = self._conflict_wait
        task = self.task
        if not isinstance(rec, dict) or task is None or task.state in FINAL_STATES:
            self._conflict_wait = None
            return False
        if task.state == PAUSED:
            return False
        grant = self._grant
        if grant is None:
            self._conflict_wait = None
            return False
        call = rec.get("call") or {}
        name = call.get("name")
        args = call.get("args") or {}
        try:
            operations = self._conflict_operations(grant, name, args, {})
        except Exception:
            operations = []
        if operations:
            coord = self._conflict_coordinator()
            for op in operations:
                if self._conflict_decide(coord, op).action == ACTION_PAUSE_ASK:
                    return False
        self._conflict_wait = None
        if task.state == WAITING_BACKGROUND:
            try:
                self._transition(RUNNING, "另一个会话已结束，继续这一步")
            except Exception:
                pass
        if self._goal_card_id:
            self._update_goal_card()
        self._save_session(emit=False)
        self._execute_tool_call(call.get("call_id"), name, args, rec.get("turn"))
        return True

    def _execute_tool_call(self, call_id, name, args, turn, *, live_token=None):
        token = self._task_token
        if self._grant is None:
            receipt = failure("revoked", executed=False)
            self._settle_turn_call(turn, {"call_id": call_id, "name": name, "args": args}, receipt)
            self._record_tool(name, args, receipt, call_id=call_id, summary="未执行")
            return receipt
        if (self._binding is not None and isinstance(args, dict) and name in PAGE_TOOLS
                and "source_id" not in args and "page_id" not in args):
            args = dict(args, source_id=self._binding.source_id, page_id=self._binding.page_id)
        intent_id = None
        try:
            intent_id = self._before_side_effect(name, args)
        except Exception:
            intent_id = None
        self._live_token = ({"name": name, "consumed": False, "card_id": live_token}
                            if live_token else None)
        grant = self._grant
        try:
            grant.last_user_text = self._latest_user_text()
            self._sync_intent_guards(grant)
            self._sync_target_guards(grant)
        except Exception:
            pass
        self._in_flight_step = {"name": name, "token": token}
        self._conflict_active_call_id = call_id
        started = _now()
        deferred = None
        try:
            guarded = self._binding_call_guard(name, args, grant)
            if guarded is not None:
                result = guarded
            else:
                result = grant.call(name, args)
                if isinstance(result, DeferredCall):
                    deferred = result
                    result = None
        except Exception:
            result = failure("operation_failed")
        finally:
            self._in_flight_step = None
            self._live_token = None
            if self._conflict_active_call_id == call_id:
                self._conflict_active_call_id = ""
        if deferred is not None:
            self._begin_deferred(call_id, name, args, turn, deferred, token=token,
                                 started=started, intent_id=intent_id)
            return deferred
        if self.closed or token != self._task_token:
            # The task was stopped/replaced while the call ran: discard without bookkeeping.
            return result if isinstance(result, dict) else failure("operation_failed")
        return self._complete_tool_call(call_id, name, args, turn, result,
                                        token=token, started=started, intent_id=intent_id)

    def _complete_tool_call(self, call_id, name, args, turn, result, *, token, started,
                            intent_id):
        """Shared UI-thread tail for normal and deferred tool calls."""
        duration = _now() - started
        if not isinstance(result, dict):
            result = failure("operation_failed")
        if self.closed or token != self._task_token:
            # The task was stopped/replaced while the call ran: discard without bookkeeping.
            return result
        meta = self._conflict_call_meta.pop(call_id, None) if call_id else None
        if isinstance(meta, dict) and meta and result.get("ok"):
            result = dict(result, **meta)
        if not result.get("ok") and result.get("error_code") == "conflict_hold":
            try:
                self._clear_intent(intent_id, result, name, args)
            except Exception:
                pass
            self._open_conflict_card(call_id, name, args, turn, result)
            return result
        if (not result.get("ok")
                and result.get("error_code") == "view_confirm_required"
                and self._binding is not None and self._grant is not None
                and self.task is not None and self.task.state not in FINAL_STATES):
            try:
                self._clear_intent(intent_id, result, name, args)
            except Exception:
                pass
            self._open_view_confirm_card(call_id, name, args, turn, result)
            return result
        if (result.get("ok") and name == "manage_view" and isinstance(args, dict)
                and args.get("action") in _VIEW_ACTIONS_CHANGING):
            self._clear_view_confirm_state()
        if (result.get("ok") and self._binding is not None
                and name in ("operate_control", "create_result", "manage_view",
                             "commit_result", "run_selection_edc")):
            try:
                self._refresh_binding_after_change()
            except Exception:
                pass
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
        try:
            self._track_result_page(name, args, result)
        except Exception:
            pass
        if isinstance(result, dict) and result.get("ok"):
            try:
                if name == "operate_control":
                    control_id = str((args or {}).get("control_id") or "")
                    try:
                        from bandscope.app.agent_controls import control_effect
                        effect = control_effect(control_id)
                    except Exception:
                        effect = "data" if control_id == "denoise" else "display"
                    if effect == "display":
                        sid_src = str(result.get("source_id")
                                      or (args or {}).get("source_id")
                                      or (self._binding.source_id if self._binding else ""))
                        pid = str(result.get("page_id")
                                  or (args or {}).get("page_id")
                                  or (self._binding.page_id if self._binding else ""))
                        digest = self._display_digest(sid_src, pid)
                        if digest and pid:
                            self._conflict_coordinator().note_display_state(
                                pid, digest, self._session_id())
                if name in ("load_project", "reload_project"):
                    self._remember_trial_owner(
                        str((args or {}).get("project_id")
                            or (self._binding.project_id if self._binding else "")))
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
            self._background_tokens[bg["task_id"]] = token
        if name == "run_oneshot_code" and isinstance(result, dict) and not result.get("ok"):
            code = str(result.get("error_code") or "")
            if code not in ("declined", "revoked", "cancelled", "not_executed",
                            "not_authorized", "repeated_operation", "target_mismatch",
                            "target_invalid", "no_target", "stale_target"):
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
        binding_reason = ""
        if self._binding is not None:
            if isinstance(result, dict) and result.get("error_code") == "target_invalid":
                binding_reason = (str(result.get("reason") or "")
                                  or invalid_reason(self.window, set(self.selected_sources),
                                                    self._binding)
                                  or "page_deleted")
            else:
                binding_reason = invalid_reason(self.window, set(self.selected_sources),
                                                self._binding)
        if (binding_reason and self.task is not None
                and self.task.state not in FINAL_STATES):
            self._stop_binding_lost(binding_reason)
            return result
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
        self._clear_view_confirm_state()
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
        self._clear_view_confirm_state()
        self._release_grant(end_turn=True)
        self._memory = None
        self.builtin = None
        if self.session is not None:
            self.session.work_mode = self.work_mode
        try:
            self._notify_unseen_results()
        except Exception:
            pass
        self._save_session(emit=True)

    def _finish_plan_missing(self):
        self._close_turn("plan_missing")
        task = self.task
        if task is not None and task.state not in FINAL_STATES:
            self._transition(STOPPED, "计划模式下未提交计划卡")
        self._clear_view_confirm_state()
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
        texts = {
            "timeout": "模型请求超时",
            "empty_reply": "模型没有返回内容",
            "incomplete_response": "回复被截断或被内容过滤",
            "unknown_tool": "模型请求了当前不支持的操作",
            "unexpected_tools": "模型返回了意外的操作请求",
            "unpaired_calls": "操作编号缺失或重复，本批操作没有执行",
            "no_provider": "还没有配置模型服务",
            "missing_key": "请填写模型服务密钥",
            "profile_changed": "已保存的模型配置发生变化",
            "invalid_service": "请填写 HTTPS 或本机服务地址及模型名",
            "invalid_limits": "上限设置不合法",
            "image_declined": "未发送图片",
            "HTTP 400": "服务拒绝了请求，请检查模型名和设置",
            "HTTP 401": "服务拒绝了密钥，请重新填写",
            "HTTP 402": "请检查模型服务账户余额",
            "HTTP 404": "服务地址或模型名不存在",
            "HTTP 429": "服务请求过于频繁，请稍后重试",
            "HTTP 500": "模型服务内部错误，请稍后重试",
            "stale_target": "确认期间页面或选区发生变化，已拒绝该操作",
        }

        def plain_message():
            message = texts.get(code)
            if message:
                return message
            if code.startswith("HTTP"):
                return "模型服务返回错误"
            if isinstance(exc, TimeoutError):
                return "模型请求超时"
            return "模型请求未完成"

        if self.task.state == PAUSED:
            self._close_turn(code)
            self._resume_prompt = self._resume_prompt or "请核对模型设置或稍后继续未完成的任务，不要重复已完成步骤。"
            self._notice(plain_message() + "，进度已保留。", code[:64])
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
                self._transition(PAUSED, "自动修正已暂停，已保留进度")
            if self._goal_card_id:
                self._update_goal_card()
            self._notice("自动修正已暂停，请核对目标和设置。", "recovery_limit")
            self._save_session(emit=True)
            return
        if code == "context_exceeded":
            self._close_turn(code)
            self._paused_from = RUNNING
            self._resume_prompt = "对话已超出设置的上下文长度，请调大上下文长度或新开对话。"
            if self.task.state not in FINAL_STATES:
                self._transition(PAUSED, "对话已超出设置的上下文长度")
            if self._goal_card_id:
                self._update_goal_card()
            self._notice("对话已超出设置的上下文长度，请调大上下文长度或新开对话。", "context_exceeded")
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
        message = plain_message()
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
        expected = self._background_tokens.get(task_id)
        if (self.closed or self.task.state in FINAL_STATES or expected is None
                or expected != self._task_token):
            self._background_tokens.pop(task_id, None)
            if self._waiting_background == task_id:
                self._waiting_background = None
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
        self._background_tokens.pop(task_id, None)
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

    def _human_artifact_label(self, ref, label=""):
        value = str(label or ref or "").strip()
        if not value:
            return ""
        if re.fullmatch(r"[0-9a-f]{24}", value):
            return ""
        if not _HEX_PAGE_ID.match(value):
            return value
        title = ""
        for sid, pid, stored_title in list(getattr(self, "_result_pages", []) or []):
            if str(pid) == value and isinstance(stored_title, str) and stored_title.strip():
                title = stored_title.strip()
                break
        if not title:
            workspace = getattr(self.window, "left_workspace", None)
            finder = getattr(workspace, "page_by_id", None) if workspace is not None else None
            if callable(finder):
                try:
                    spec = finder(value)
                except Exception:
                    spec = None
                if spec is not None:
                    title = str(getattr(spec, "title", "") or "").strip()
        if not title:
            binding = self._binding
            if binding is not None and str(getattr(binding, "page_id", "")) == value:
                title = str(getattr(binding, "page_title", "") or "").strip()
        if not title:
            manager = getattr(self.window, "source_manager", None)
            sid = ""
            owner_of = getattr(manager, "owner_of", None) if manager is not None else None
            if callable(owner_of):
                try:
                    sid = str(owner_of(value) or "")
                except Exception:
                    sid = ""
            candidates = [sid] if sid else []
            if manager is not None and not candidates:
                try:
                    for source in manager:
                        source_id = str(getattr(source, "session_id", "") or "")
                        pages = getattr(source, "page_ids", None)
                        if source_id and pages is not None and value in pages:
                            candidates.append(source_id)
                except Exception:
                    pass
            for source_id in candidates:
                if not source_id:
                    continue
                try:
                    title = str(page_title(self.window, source_id, value) or "").strip()
                except Exception:
                    title = ""
                if title:
                    break
        return title or "结果页"

    def _artifact_labels(self):
        labels = []
        for item in self._goal_artifacts():
            label = self._human_artifact_label(item.get("ref"), item.get("label"))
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
        self._ambiguous_pending = None
        if not self._restorable_pending:
            if self.task is not None and self.task.state == PAUSED:
                return self.resume()
            return False
        task = self.task
        if task is None:
            return False
        self._sync_external_config()
        self._reset_runtime_only_keep_task()
        self._new_batch()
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
            if self._task_needs_target():
                target = normalize_target(self._target) if self._target is not None else None
                if target is not None:
                    self._activate_binding(target)
            self._sync_target_guards(self._grant)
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
        self._abandon_deferred("reset")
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
        self._skill_cards = {}
        self._plugin_records = {}
        self._cards = {}
        self._card_meta = {}
        self._live_token = None
        self._waiting_background = None
        self._background_wait_since = None
        self._pending_reply_text = None
        self._resume_prompt = None
        self._pending_turn_prompt = None
        self._pending_turn_reset_segment = False
        self._pending_intent_directives = []
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._clear_view_confirm_state()
        self._binding = None
        self._pending_binding_revision = None
        self._result_pages = []
        self._background_tokens = {}
        self._in_flight_step = None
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
        self._conflict_hold = None
        self._conflict_wait = None
        self._conflict_override = None
        self._conflict_active_call_id = ""
        self._conflict_call_meta = {}

    def _start_restored_task(self, differences, redo=False, instruction=""):
        task = self.task
        if task is None:
            return False
        self._restorable_pending = False
        self._new_batch()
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
            if self._task_needs_target() and self._binding is None:
                target = normalize_target(self._target) if self._target is not None else None
                if target is not None:
                    self._activate_binding(target)
            self._sync_target_guards(self._grant)
        self._conflict_task_start(self._binding)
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
        self._plan_no_card_retry = False
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._clear_view_confirm_state()
        self._pending_intent_directives = []
        self._background_tokens = {}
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
        jobs = self.jobs
        if jobs is not None:
            try:
                jobs.reap()
                jobs.drain()
            except Exception:
                pass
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
        if self._binding is not None and task.state not in FINAL_STATES:
            reason = invalid_reason(self.window, self.selected_sources, self._binding)
            if reason:
                self._stop_binding_lost(reason)
                return
        if self._deferred is not None:
            self._poll_deferred()
            return
        if task.state == PAUSED:
            if self._waiting_background:
                self._poll_background()
            return
        if task.state in FINAL_STATES:
            return
        if self._conflict_wait is not None:
            self._poll_conflict_wait()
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
