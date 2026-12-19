# -*- coding: utf-8 -*-
"""Agent 会话回合控制器：把旧 `app/agent_task_controller.py` 的核心回合编排迁入 2.0。

职责：
- 按会话独立维护回合状态：发送用户消息 → 系统提示词组装 → 模型请求（可注入离线
  确定性 transport）→ 工具批处理 → 文本回复收尾；
- 统一三档授权下，ASK 档遇写操作生成「权限卡」等待用户批准/拒绝；
- `ask_user` 生成「提问卡」等待真实回答，`present_plan` 生成「计划卡」且待决期间
  仅允许只读工具，`update_goal` 维护目标卡与验收条件，`propose_skill` 生成可编辑
  Skill 预览卡；
- 作者模式工程操作后生成/更新插件卡（测试、加载、热重载、回滚均经运行时工具）；
- 所有回合条目写入 `Session.entries` 并保存，供左栏会话列表与右栏工具历史展示。

不访问宿主私有字段；模型请求只使用 deepseek.Turn，工具只经 runtime.execute_tool。
"""
from __future__ import annotations

import hashlib
import json
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.plugin import PLUGIN_ID_PATTERN

from . import intent as intent_module
from . import prompts
from .deepseek import MAX_CONTEXT, MIN_CONTEXT, Turn
from .sessions import Session, auto_title, clean_history, jsonable, tool_entry
from .skills import SkillStore
from .task_state import (
    BLOCKED,
    BLOCKED_CRITERION,
    DONE,
    PAUSED,
    PASSED,
    PENDING,
    PREPARING,
    RUNNING as TASK_RUNNING,
    STOPPED,
    WAITING_ANSWER,
    WAITING_BACKGROUND,
    WAITING_PERMISSION,
    WAITING_PLAN,
    Criterion,
    TaskRecord,
    transition,
)
from .tools import TOOLS, Rejected, failure, is_write, toolset

_READ_ONLY_DURING_PLAN = frozenset({
    "get_workspace", "describe_page", "observe_plot", "measure", "preview",
    "inspect_controls", "run_selection_edc", "list_page_types", "list_plugin_actions",
    "describe_plugin_action", "inspect_plugin_contracts", "query_plugin_api",
    "list_projects", "find_project", "read_project_file", "diff_project", "check_project",
    "task_status", "task_stop", "ask_user", "present_plan", "update_goal",
})

_SUMMARY_LIMIT = 300
_FORBIDDEN_EVIDENCE = frozenset({
    "已完成", "完成", "done", "completed", "complete", "请求已发出", "请求已发送",
    "requestsent", "后台任务已启动", "后台已启动", "backgroundtaskstarted",
    "backgroundstarted", "代码已写完", "codewritten", "已启动", "started",
    "已写好", "written", "已发送", "sent",
})
_NO_RECORD_ERROR_CODES = frozenset({
    "not_executed", "repeated_operation", "declined", "image_declined",
    "revoked", "cancelled", "request_conflict",
})
_FINAL_TASK_STATES = frozenset({DONE, STOPPED})
_DEFERRED_TOOLS = frozenset({
    "measure", "export_1d", "export_map", "test_project", "test_plugin_interaction",
    "run_oneshot_code",  # Plugin commands can touch Qt and must stay on the UI thread.
})
_PROJECT_TOOLS = frozenset({
    "read_project_file", "write_project_file", "delete_project_file", "diff_project",
    "check_project", "test_project", "test_plugin_interaction", "load_project",
    "reload_project", "rollback_project",
})
_DEFERRED_TIMEOUTS = {
    "measure": 180.0,
    "export_1d": 60.0,
    "export_map": 60.0,
    "test_project": 60.0,
    "test_plugin_interaction": 60.0,
    "run_plugin_action": 60.0,
    "run_oneshot_code": 30.0,
}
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


class _BoolDict(dict):
    """Dict receipt whose truthiness follows its ok field (legacy bool compatibility)."""

    def __bool__(self) -> bool:
        return bool(self.get("ok"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()



def _card_id(prefix: str) -> str:
    return prefix + "-" + uuid.uuid4().hex[:12]


def _safe_json(value: Any) -> Any:
    try:
        return jsonable(value)
    except Exception:
        return str(value)


class _TurnAdapter:
    """给 deepseek.Turn.settle 的最小会话适配器：只取图片，不暴露运行时。"""

    def __init__(self, controller: "ChatController") -> None:
        self._controller = controller

    def take_image(self, image_id: str) -> Optional[bytes]:
        return self._controller.runtime.take_image(image_id)


class ChatController:
    """One session's turn orchestration state machine."""

    def __init__(self, runtime: Any, session_id: Optional[str] = None, *,
                 config: Any = None, transport: Any = None, skill_store: Any = None) -> None:
        self.runtime = runtime
        session = runtime.load_session(session_id) if session_id else runtime.active_session()
        if session is None:
            session = runtime.active_session()
        self.session_id = session.id
        self.config = config if config is not None else runtime.config
        self.transport = transport  # None → deepseek.stream (resolved in _start_request)
        if skill_store is None:
            skill_store = getattr(runtime, "skill_store", None)
        if skill_store is None:
            skill_store = getattr(self.config, "skill_store", None)
        self.skill_store = skill_store
        self.state = "idle"
        self.builtin: Optional[str] = None
        self.skills: List[str] = []
        self.oneshot = False
        try:
            self.effort = str(getattr(self.config, "effort", "max") or "max")
        except Exception:
            self.effort = "max"
        self.paused = False
        self.last_error = ""
        self.plan: Optional[Dict[str, Any]] = None
        self.plan_pending = False
        self.task: Optional[TaskRecord] = None
        self.cards: Dict[str, Dict[str, Any]] = {}
        self.transcript: List[Dict[str, Any]] = []
        self._turn: Optional[Turn] = None
        self._turn_index = 0
        self._turn_started = 0.0
        self._user_text = ""
        self._pending_batch: List[Tuple[str, str, Dict[str, Any]]] = []
        self._held_call: Optional[Dict[str, Any]] = None
        self._current_call: Optional[Tuple[str, str, Dict[str, Any]]] = None
        self._worker: Optional[threading.Thread] = None
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._delta_queue: "queue.Queue[Tuple[str, str]]" = queue.Queue()
        self._paused_state: str = "idle"
        self._last_response: Any = None
        self._cancelled = False
        self._closed = False
        self._last_call_started = 0.0
        self._card_order: List[str] = []
        self._pause_after_batch = False
        self._listeners: List[Any] = []
        self.viewed = True
        self._restorable_pending = False
        self._restore_differences: List[str] = []
        self._restore_choice_cards: Dict[str, Dict[str, Any]] = {}
        self._ambiguous_pending: Optional[Dict[str, Any]] = None
        self._pending_intent_directives: List[str] = []
        self._cancelled_steps: List[str] = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._view_confirm: Optional[Dict[str, Any]] = None
        self._view_switch_consented = False
        self._conflict_hold: Optional[Dict[str, Any]] = None
        self._conflict_wait: Optional[Dict[str, Any]] = None
        self._deferred: Optional[Dict[str, Any]] = None
        self._task_token = 0
        self._stream_text = ""
        self._stream_reasoning = ""
        self._goal_card_id = ""
        self._queued_appends: List[Dict[str, Any]] = []
        self._question_supplement: Dict[str, str] = {}
        self._restore_project_cards(session)
        self._hydrate_session_task()

    # ------------------------------------------------------------------ 基础状态
    @property
    def session(self) -> Session:
        session = self.runtime.load_session(self.session_id)
        if session is None:
            session = self.runtime.active_session()
            self.session_id = session.id
        return session

    def add_listener(self, callback: Any) -> None:
        if callable(callback) and callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Any) -> None:
        try:
            self._listeners.remove(callback)
        except ValueError:
            pass

    def _emit(self, topic: str, payload: Optional[Mapping[str, Any]] = None) -> None:
        data = dict(payload or {})
        data.setdefault("session_id", self.session_id)
        data.setdefault("state", self.state)
        try:
            self.runtime._publish("builtin.agent." + topic, data)
        except Exception:
            pass
        for callback in list(self._listeners):
            try:
                callback(topic, data)
            except Exception:
                pass

    def _pet(self, state: Optional[str] = None) -> None:
        try:
            self.runtime._refresh_pet(state)
        except Exception:
            pass

    def _save_session(self) -> None:
        try:
            self.runtime.sessions_store.save(self.session)
        except Exception:
            pass

    def _record_entry(self, entry: Mapping[str, Any]) -> None:
        session = self.session
        data = dict(entry)
        data.setdefault("time", time.time())
        data.setdefault("turn", self._turn_index)
        session.entries.append(data)
        session.updated = time.time()
        self.transcript.append(data)
        self._save_session()
        self._emit("entry", {"entry": _safe_json(data)})
        return data

    def _record_card(self, card: Dict[str, Any], *, reanchor: bool = False) -> Dict[str, Any]:
        card = _safe_json(card)
        card.setdefault("status", "open")
        card.setdefault("created", time.time())
        self.cards[card["card_id"]] = card
        if reanchor and card["card_id"] in self._card_order:
            self._card_order.remove(card["card_id"])
            self._card_order.append(card["card_id"])
        elif card["card_id"] not in self._card_order:
            self._card_order.append(card["card_id"])
        entry = dict(card)
        if reanchor:
            entry["reanchor"] = True
        entry["time"] = time.time()
        entry["turn"] = self._turn_index
        self.session.entries.append(entry)
        self.session.updated = time.time()
        self._save_session()
        self._emit("card", {"card": card})
        return card

    def _update_card(self, card_id: str, *, reanchor: bool = False, **changes: Any) -> Optional[Dict[str, Any]]:
        card = self.cards.get(card_id)
        if card is None:
            return None
        card.update(_safe_json(changes))
        card["updated"] = time.time()
        if reanchor and card_id in self._card_order:
            self._card_order.remove(card_id)
            self._card_order.append(card_id)
        entry = dict(card)
        if reanchor:
            entry["reanchor"] = True
        entry["time"] = time.time()
        entry["turn"] = self._turn_index
        self.session.entries.append(entry)
        self.session.updated = time.time()
        self._save_session()
        self._emit("card_updated", {"card": card})
        return card

    def _record_notice(self, text: str, code: str = "", detail: Any = None) -> None:
        entry: Dict[str, Any] = {"kind": "notice", "text": str(text)[:2000]}
        if code:
            entry["code"] = str(code)[:64]
        if detail is not None:
            try:
                entry["detail"] = json.dumps(_safe_json(detail), ensure_ascii=False)[:2000]
            except Exception:
                entry["detail"] = str(detail)[:2000]
        self._record_entry(entry)

    def _set_state(self, state: str) -> None:
        previous, self.state = self.state, state
        if self.task is not None:
            try:
                target = {
                    "idle": DONE if previous in ("running",) and state == "idle" else self.task.state,
                    "running": TASK_RUNNING,
                    "waiting_permission": WAITING_PERMISSION,
                    "waiting_question": WAITING_ANSWER,
                    "waiting_plan": WAITING_PLAN,
                    "waiting_background": WAITING_BACKGROUND,
                    "paused": PAUSED,
                    "error": STOPPED,
                }.get(state)
                if target and target != self.task.state:
                    transition(self.task, target)
                    self.session.task = self.task.to_dict()
            except Exception:
                pass
        self._pet()
        self._emit("state", {"previous": previous, "state": state})

    def describe_state(self) -> Dict[str, Any]:
        session = self.session
        return {
            "session_id": session.id,
            "title": session.title,
            "work_mode": session.work_mode,
            "project_id": session.project_id,
            "builtin": self.builtin,
            "skills": list(self.skills),
            "state": self.state,
            "paused": self.paused,
            "plan_pending": self.plan_pending,
            "plan": self.plan,
            "restorable_pending": bool(self._restorable_pending),
            "restore_differences": list(self._restore_differences),
            "cancelled_steps": list(self._cancelled_steps),
            "queued_appends": len(self._queued_appends),
            "background": dict(self.task.background) if self.task is not None and isinstance(self.task.background, dict) else {},
            "deferred": bool(self._deferred is not None),
            "conflict_wait": bool(self._conflict_wait is not None),
            "streaming_text": self._stream_text,
            "streaming_reasoning": self._stream_reasoning,
            "viewed": bool(self.viewed),
            "cards": [dict(self.cards[cid]) for cid in self._card_order if cid in self.cards],
            "open_cards": [
                dict(self.cards[cid]) for cid in self._card_order
                if cid in self.cards and self.cards[cid].get("status") == "open"
            ],
            "task": self.task.to_dict() if self.task is not None else session.task,
            "tool_history": [entry for entry in session.entries if entry.get("kind") == "tool"],
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ 设置入口
    def work_mode_locked(self) -> bool:
        """任务运行中锁定工作模式；暂停/完成/停止/空闲/错误态允许切换。"""
        state = str(getattr(self, "state", "idle") or "idle")
        if getattr(self, "paused", False) or state in ("idle", "paused", "error", "done", "stopped"):
            return False
        return True

    def set_work_mode(self, mode: str) -> Dict[str, Any]:
        if mode not in ("analysis", "authoring"):
            return failure("invalid_arguments", field="work_mode", message="未知工作模式。")
        if self.work_mode_locked():
            return failure("busy", field="work_mode",
                           message="任务运行中，请先暂停或结束任务再切换工作模式。")
        session = self.session
        session.work_mode = mode
        self._save_session()
        self._emit("mode_changed", {"work_mode": mode})
        return {"ok": True, "work_mode": mode}

    def set_project(self, project_id: Optional[str]) -> bool:
        """只允许绑定当前制作目录中的工程，清空时同步解除本会话的绑定。"""
        pid = project_id or ""
        if pid and (not PLUGIN_ID_PATTERN.fullmatch(pid) or not self.runtime.projects.exists(pid)):
            return False
        self.session.project_id = pid
        self._save_session()
        self._emit("project_changed", {"project_id": pid})
        return True

    def set_builtin(self, name: Optional[str]) -> Dict[str, Any]:
        if name not in (None, "plan", "goal"):
            return failure("invalid_arguments", field="builtin")
        self.builtin = name
        if name == "plan" and self.plan is None:
            self.plan = {"goal": "", "steps": [], "deliverables": [], "verification": ""}
        if name == "goal" and self.task is None:
            self.task = TaskRecord(session_id=self.session_id, work_mode=self.session.work_mode, builtin="goal")
        self._emit("builtin_changed", {"builtin": name})
        return {"ok": True, "builtin": name}

    def set_skills(self, ids: Sequence[str]) -> Dict[str, Any]:
        self.skills = [str(item) for item in (ids or ()) if str(item).strip()][:32]
        return {"ok": True, "skills": list(self.skills)}

    def enable_oneshot(self, enabled: bool = True) -> Dict[str, Any]:
        self.oneshot = bool(enabled)
        return {"ok": True, "oneshot": self.oneshot}

    def set_effort(self, effort: str) -> Dict[str, Any]:
        if effort not in ("off", "low", "medium", "high", "xhigh", "max"):
            return failure("invalid_arguments", field="effort")
        self.effort = effort
        try:
            setter = getattr(self.config, "set_effort", None)
            if callable(setter):
                setter(effort)
            else:
                self.config.effort = effort
        except Exception:
            pass
        return {"ok": True, "effort": effort}

    def set_policy(self, level: Any) -> Dict[str, Any]:
        return self.runtime.set_authorization_level(level)

    # ------------------------------------------------------------------ 发送与回合
    def _user_messages(self, session: Session) -> List[Dict[str, str]]:
        messages = []
        count = 0
        for entry in session.entries:
            if entry.get("kind") != "user":
                continue
            count += 1
            messages.append({"label": f"u{count}", "text": str(entry.get("text") or "")})
        return messages[-20:]

    def _selected_skills(self) -> List[Any]:
        store = self.skill_store
        if store is None or not self.skills:
            return []
        items = []
        for skill_id in self.skills:
            try:
                skill = store.get(skill_id)
            except Exception:
                skill = None
            if skill is not None:
                items.append(skill)
        return items

    def _offered_tools(self) -> Dict[str, Any]:
        extra: Dict[str, Any] = {}
        try:
            for name, entry in self.runtime.catalog().items():
                if entry.get("source") == "plugin" and entry.get("tool") is not None:
                    extra[name] = entry["tool"]
        except Exception:
            extra = {}
        return toolset(
            self.session.work_mode,
            self.builtin,
            oneshot=self.oneshot,
            chat_only=bool(getattr(self.config, "chat_only", False)),
            extra_tools=extra,
        )

    def _active_project_id(self, session: Session) -> str:
        """Current authoring project from this session only (bound card or tool history)."""
        def valid(value: Any) -> str:
            text = value.strip() if isinstance(value, str) else ""
            return text if PLUGIN_ID_PATTERN.fullmatch(text) else ""

        bound = valid(getattr(session, "project_id", ""))
        if bound:
            return bound
        for card_id in reversed(self._card_order):
            card = self.cards.get(card_id)
            if isinstance(card, Mapping) and card.get("kind") == "plugin":
                found = valid(card.get("project_id"))
                if found:
                    return found
        for entry in reversed(list(getattr(session, "entries", None) or ())):
            if not isinstance(entry, Mapping) or entry.get("kind") != "tool":
                continue
            if str(entry.get("name") or "") not in _PROJECT_TOOLS:
                continue
            for source in (entry.get("args"), entry.get("result")):
                if isinstance(source, Mapping):
                    found = valid(source.get("project_id"))
                    if found:
                        return found
        return ""

    def _project_summary(self, session: Session) -> Optional[Dict[str, Any]]:
        project_id = str(session.project_id or "").strip()
        if not project_id:
            return None
        return self.runtime.projects.summary(project_id)

    def _target_binding(self, session: Session) -> Optional[Dict[str, Any]]:
        try:
            binding = self.runtime.session_binding(session)
            if binding is None:
                return None
            if hasattr(binding, "prompt_dict"):
                return dict(binding.prompt_dict())
            return _safe_json(binding)
        except Exception:
            return None

    def _hydrate_session_task(self) -> None:
        session = self.session
        raw = session.task
        if not isinstance(raw, Mapping):
            return
        try:
            record = TaskRecord.from_dict(raw)
        except Exception:
            return
        if record.state in _FINAL_TASK_STATES:
            return
        if record.state != PAUSED:
            record.state = PAUSED
            record.reason = record.reason or "上次任务未完成，等待确认继续或结束。"
        self.task = record
        self._restorable_pending = True
        self._restore_differences = []
        if record.work_mode in ("analysis", "authoring"):
            session.work_mode = record.work_mode
            self.work_mode = record.work_mode
        self.builtin = record.builtin if record.builtin in ("plan", "goal") else None
        self.skills = [str(item) for item in (record.skills or ()) if str(item).strip()][:32]
        if record.builtin == "goal":
            self._goal_card_id = "goal-" + record.id[:10]

    # ------------------------------------------------------------------ intent 文本链
    def _explicit_path_request(self, text: Any) -> Optional[str]:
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

    def _progress_answer(self) -> str:
        task = self.task
        if task is None:
            return "当前没有正在进行的任务。"
        criteria = list(task.criteria or [])
        passed = sum(1 for item in criteria if getattr(item, "state", "") == PASSED)
        total = len(criteria)
        parts = ["当前状态：" + str(task.state)]
        if task.goal:
            parts.append("目标：" + str(task.goal)[:80])
        if total:
            parts.append(f"验收条件已通过 {passed}/{total}")
        if task.steps:
            last = task.steps[-1]
            text = last.get("text") if isinstance(last, Mapping) else str(last)
            if text:
                parts.append("当前步骤：" + str(text)[:80])
        if isinstance(task.usage, Mapping) and task.usage.get("requests"):
            parts.append(f"已请求模型 {task.usage.get('requests')} 次")
        if task.segments:
            parts.append(f"已执行 {task.segments} 段")
        return "；".join(parts) + "。"

    def _record_intent_user(self, prompt: str) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "kind": "user", "text": str(prompt), "id": "u-" + uuid.uuid4().hex[:12],
            "time": time.time(), "turn": self._turn_index,
        }
        if self.builtin:
            entry["builtin"] = self.builtin
        if self.skills:
            entry["skills"] = list(self.skills)
        return self._record_entry(entry)

    def _track_blank_view_user(self, prompt: str) -> None:
        if intent_module.blank_view_request(prompt):
            self._blank_view_requested = True
            return
        if self._blank_view_requested and intent_module.has_consent(prompt):
            self._blank_view_consented = True

    def _supplement_open_question(self, prompt: str) -> bool:
        held = self._held_call
        if not isinstance(held, Mapping):
            return False
        card = self.cards.get(str(held.get("card_id") or ""))
        if not isinstance(card, Mapping) or card.get("kind") != "question" or card.get("status") != "open":
            return False
        questions = list(card.get("questions") or ())
        if len(questions) == 1 and isinstance(questions[0], Mapping) and questions[0].get("allow_text"):
            qid = str(questions[0].get("id") or "q1")
            result = self.answer_question(str(card["card_id"]), {qid: {"values": [], "text": str(prompt)}})
            return bool(result.get("ok"))
        supplements = getattr(self, "_question_supplement", None)
        if supplements is None:
            supplements = {}
            self._question_supplement = supplements
        supplements[str(card["card_id"])] = str(prompt)
        self._notice("已将输入作为问题卡的补充回答；请选择选项后提交。", "answer_supplement")
        return True

    def _notice(self, text: str, code: str = "", detail: Any = None) -> None:
        self._record_notice(text, code=code, detail=detail)

    def _intent_context(self) -> intent_module.IntentContext:
        task = self.task
        active = bool(task is not None and task.state not in _FINAL_TASK_STATES
                      and not self._restorable_pending)
        pending: List[str] = []
        done: List[str] = []

        def add_step(title: Any, is_done: bool) -> None:
            value = str(title or "").strip()
            if not value:
                return
            if value in pending:
                pending.remove(value)
            if value in done:
                done.remove(value)
            (done if is_done else pending).append(value)

        steps = []
        for card in self.cards.values():
            if isinstance(card, Mapping) and card.get("kind") == "plan" and card.get("status") == "open":
                steps = list((card.get("plan") or {}).get("steps") or ())
                break
        if not steps and task is not None:
            steps = list(task.steps or [])
        for step in steps:
            if isinstance(step, Mapping):
                title = step.get("text") or step.get("title") or ""
                marker = str(step.get("status") or "").strip().lower()
                is_done = bool(step.get("done") is True or step.get("completed") is True
                               or marker in ("done", "completed", "passed", "finished", "完成", "已执行"))
            else:
                title, is_done = step, False
            add_step(title, is_done)
        if task is not None:
            for criterion in task.criteria:
                if isinstance(criterion, Criterion):
                    add_step(criterion.text, criterion.state == PASSED)
        parts: List[str] = []
        for card in self.cards.values():
            if not isinstance(card, Mapping) or card.get("status") != "open":
                continue
            if card.get("kind") == "question":
                for question in card.get("questions") or ():
                    if isinstance(question, Mapping):
                        for key in ("prompt", "context"):
                            value = str(question.get(key) or "").strip()
                            if value:
                                parts.append(value)
            elif card.get("kind") in ("choice", "plan", "conflict"):
                for key in ("prompt", "context", "message"):
                    value = str(card.get(key) or "").strip()
                    if value:
                        parts.append(value)
        if not parts and isinstance(self._ambiguous_pending, Mapping):
            value = str(self._ambiguous_pending.get("ask") or "").strip()
            if value:
                parts.append(value)
        return intent_module.IntentContext(
            task_active=active,
            restorable_pending=bool(self._restorable_pending),
            state=str(task.state) if task is not None else "",
            open_question=" ".join(parts).strip(),
            pending_steps=tuple(pending),
            done_steps=tuple(done),
            ambiguous_pending=bool(self._ambiguous_pending),
        )

    def _cancel_step_directive(self, step: str, step_done: bool = False) -> str:
        label = str(step or "当前这一步")
        if step_done:
            return (f"用户取消了「{label}」这一步。这一步已经执行或已生效，请先用一句话向用户说明现状，"
                    "不要回滚或改动已有结果；请不要重复执行它，按剩余目标继续。")
        return (f"用户取消了「{label}」这一步。请不要执行它，按剩余目标继续；"
                "如果这一步已经执行或已生效，先用一句话向用户说明现状，不要回滚或改动已有结果。")

    def _handle_ambiguous_text(self, prompt: str) -> bool:
        self._ambiguous_pending = None
        if not self._restorable_pending:
            self._track_blank_view_user(prompt)
        self._pending_intent_directives.append(
            "用户没有直接回答澄清问题；请按用户的新消息继续，不要重复追问同一个问题。")
        task = self.task
        if self._supplement_open_question(prompt):
            if task is not None and task.state == PAUSED:
                self.resume()
            return True
        self._record_intent_user(prompt)
        if task is not None and task.state == PAUSED:
            self.resume()
        return True

    def _is_plain_cancel_phrase(self, text: Any) -> bool:
        value = str(text or "")
        if not intent_module.looks_like_cancel_command(value):
            return False
        compact = re.sub(r"\s+", "", value)
        for token in ("取消这次任务", "取消当前任务", "停止这次任务", "停止当前任务",
                      "结束这次任务", "不要做了", "不用做了", "不做了", "算了",
                      "取消", "停止", "停掉", "终止", "结束", "暂停", "不用了"):
            compact = compact.replace(token, "")
        compact = re.sub(r"[，。,.!！?？、；;：:吧了啊呀呢哦～~]+", "", compact)
        return not compact

    def _handle_intent_text(self, prompt: str, *, allow_ambiguous: bool = True) -> bool:
        context = self._intent_context()
        decision = intent_module.classify(prompt, context)
        task = self.task
        active = context.task_active
        if decision.kind == intent_module.INTENT_NONE:
            if context.ambiguous_pending:
                return self._handle_ambiguous_text(prompt)
            if (not context.task_active and not self._restorable_pending
                    and self._is_plain_cancel_phrase(prompt)):
                self._record_intent_user(prompt)
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
                return True
            return False
        if not self._restorable_pending:
            self._track_blank_view_user(prompt)
        if decision.kind == intent_module.INTENT_STOP:
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if self._restorable_pending:
                return bool(self.restore_end().get("ok"))
            if active:
                self.stop()
            else:
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
            return True
        if decision.kind == intent_module.INTENT_PAUSE:
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if self._restorable_pending:
                self._notice("上一次的任务还没结束。请先选择「继续」或「结束任务」。", "restore_pending")
            elif active:
                self.pause()
                self._notice("好的，先暂停。进度已保留，随时可以继续。", "paused")
            else:
                self._notice("好的，现在没有正在进行的任务。", "no_active_task")
            return True
        if decision.kind == intent_module.INTENT_RESUME:
            if task is not None and task.state == PAUSED and not self._restorable_pending:
                was_ambiguous = bool(self._ambiguous_pending)
                self._ambiguous_pending = None
                if was_ambiguous and self._supplement_open_question(prompt):
                    self.resume()
                    self._notice("好的，继续。", "resumed")
                    return True
                self._record_intent_user(prompt)
                self.resume()
                self._notice("好的，继续。", "resumed")
                return True
            if context.ambiguous_pending:
                self._ambiguous_pending = None
            return False
        if decision.kind == intent_module.INTENT_CANCEL_STEP:
            if not active:
                if not self._restorable_pending and not intent_module.looks_like_cancel_command(prompt):
                    return False
                self._ambiguous_pending = None
                self._record_intent_user(prompt)
                if self._restorable_pending:
                    self._notice("上一次的任务还没结束。请先选择「继续」或「结束任务」。", "restore_pending")
                else:
                    self._notice("好的，现在没有正在进行的任务。", "no_active_task")
                return True
            was_ambiguous = bool(self._ambiguous_pending)
            stored = self._ambiguous_pending if isinstance(self._ambiguous_pending, Mapping) else {}
            steps: List[str] = []
            for item in (decision.steps or ()):
                value = str(item or "").strip()
                if value and value not in steps:
                    steps.append(value)
            if not steps and decision.step:
                steps.append(str(decision.step).strip())
            if not steps and stored.get("step"):
                steps.append(str(stored.get("step") or "").strip())
            if not steps:
                steps.append("当前这一步")
            done_steps = {str(item or "").strip() for item in (decision.done_steps or ()) if str(item or "").strip()}
            if not (decision.steps or decision.step):
                if stored.get("step_done") and stored.get("step"):
                    done_steps.add(str(stored.get("step") or "").strip())
            elif decision.step_done and decision.step:
                done_steps.add(str(decision.step).strip())
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            for step in steps:
                if not step:
                    continue
                step_done = step in done_steps
                if not step_done and step not in self._cancelled_steps:
                    self._cancelled_steps.append(step)
                self._pending_intent_directives.append(self._cancel_step_directive(step, step_done))
            self._notice("已记下跳过这一步：" + "、".join(steps[:4]), "intent_cancel_step")
            if was_ambiguous and task is not None and task.state == PAUSED:
                self.resume()
            return True
        if decision.kind == intent_module.INTENT_AMBIGUOUS:
            if not allow_ambiguous:
                return False
            was_ambiguous = bool(self._ambiguous_pending)
            stored = self._ambiguous_pending if isinstance(self._ambiguous_pending, Mapping) else {}
            self._ambiguous_pending = None
            self._record_intent_user(prompt)
            if active:
                self.pause()
                if was_ambiguous and stored:
                    step = str(stored.get("step") or decision.step or "")
                    ask = str(stored.get("ask") or decision.ask or "是跳过当前这一步，还是整个任务都停下？")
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

    def _resolve_view_confirm(self, consent: bool, *, via: str = "card", text: str = "") -> bool:
        rec = self._view_confirm
        if not isinstance(rec, dict):
            return False
        rec["status"] = "resolved" if consent else "declined"
        rec["resolved_via"] = str(via or "")
        self._view_confirm = None
        self._view_switch_consented = bool(consent)
        card_id = str(rec.get("card_id") or "")
        if card_id and card_id in self.cards:
            self._update_card(card_id, status="resolved" if consent else "declined", resolved=time.time())
        return True

    def _before_side_effect(self, name: str, args: Mapping[str, Any]) -> Optional[str]:
        if self.task is None or not is_write(name, args) or not isinstance(args, Mapping):
            return None
        intent = {
            "kind": "intent", "id": "intent-" + uuid.uuid4().hex[:8], "tool": str(name),
            "digest": self._digest_value(dict(args)), "time": time.time(),
            "scope": int((self.task.usage or {}).get("scope_version", 1) or 1),
            "status": "started",
        }
        if name in ("export_1d", "export_map"):
            intent["filename"] = str(args.get("filename") or "")
        if name in ("write_project_file", "delete_project_file"):
            intent["project_id"] = str(args.get("project_id") or "")
            intent["path"] = str(args.get("path") or "")
            if name == "write_project_file" and isinstance(args.get("content"), str):
                intent["content_sha256"] = hashlib.sha256(args["content"].encode("utf-8")).hexdigest()
        if name in ("create_result", "run_selection_edc", "manage_view", "operate_control", "commit_result"):
            intent["source_id"] = str(args.get("source_id") or "")
            intent["page_id"] = str(args.get("page_id") or "")
            workspace = getattr(self.runtime, "workspace", None)
            if workspace is not None:
                try:
                    pages = [str(getattr(item, "page_id", "") or "")
                             for item in (workspace.list_pages() or ())]
                    if intent["source_id"]:
                        pages = [str(getattr(item, "page_id", "") or "")
                                 for item in (workspace.list_pages() or ())
                                 if str(getattr(item, "source_id", "") or "") == intent["source_id"]]
                    intent["before_pages"] = pages[:256]
                except Exception:
                    pass
        self.task.pending.append(intent)
        if len(self.task.pending) > 32:
            keep = [item for item in self.task.pending
                    if not (isinstance(item, Mapping) and item.get("kind") == "intent")
                    or item.get("status") == "unverified"]
            intents = [item for item in self.task.pending
                       if isinstance(item, Mapping) and item.get("kind") == "intent"]
            self.task.pending = keep + intents[-16:]
        self.session.task = self.task.to_dict()
        self._save_session()
        return str(intent["id"])

    def _clear_intent(self, intent_id: Optional[str], result: Any, name: str,
                      args: Mapping[str, Any]) -> bool:
        if self.task is None or not intent_id:
            return True
        item = next((entry for entry in self.task.pending
                     if isinstance(entry, dict) and entry.get("id") == intent_id), None)
        if item is None:
            return True
        if isinstance(result, Mapping) and result.get("ok"):
            self.task.pending.remove(item)
            self.session.task = self.task.to_dict()
            return True
        code = str(result.get("error_code") or "") if isinstance(result, Mapping) else ""
        executed = result.get("executed") if isinstance(result, Mapping) else None
        no_side_effect = {
            "declined", "repeated_operation", "request_conflict", "not_authorized",
            "not_executed", "invalid_arguments", "file_exists", "invalid_destination",
            "source_not_found", "stale_target", "revoked", "unsupported_format",
            "unsupported_page_kind", "no_selections", "invalid_selection", "view_limit",
            "protected_page", "image_declined", "invalid_value", "stale_source",
        }
        if code in no_side_effect or executed is False:
            self.task.pending.remove(item)
            self.session.task = self.task.to_dict()
            return True
        item["status"] = "unverified"
        if code:
            item["error_code"] = code[:64]
        self.session.task = self.task.to_dict()
        return False

    def _check_intent(self, item: Mapping[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
        tool = str(item.get("tool") or "")
        scope = int(item.get("scope", 1) or 1)
        if tool in ("export_1d", "export_map"):
            filename = str(item.get("filename") or "")
            directory = self._export_directory()
            if filename and directory is not None:
                try:
                    path = directory / filename
                    if path.is_file() and path.stat().st_size > 0:
                        digest = _sha256_file(path)
                        return True, {
                            "tool": tool, "kind": "file", "ref": filename, "digest": digest,
                            "facts": {"filename": filename, "sha256": digest}, "refs": [filename],
                            "scope": scope, "summary": "核对后复用已写入文件：" + filename,
                        }
                except OSError:
                    pass
            return False, None
        if tool in ("write_project_file", "delete_project_file"):
            project_id = str(item.get("project_id") or "")
            path = str(item.get("path") or "")
            if not project_id or not path:
                return False, None
            previous = getattr(self.runtime, "_suppress_tool_record", False)
            self.runtime._suppress_tool_record = True
            try:
                read = self.runtime.execute_tool("read_project_file", {
                    "project_id": project_id, "path": path,
                }, session_id=self.session_id)
            except Exception:
                read = None
            finally:
                self.runtime._suppress_tool_record = previous
            if not isinstance(read, Mapping):
                return False, None
            if tool == "delete_project_file":
                if read.get("ok") is False and read.get("error_code") in (
                        "not_found", "missing", "file_not_found", "no_such_file"):
                    return True, {
                        "tool": tool, "facts": {"deleted": True, "path": path, "project_id": project_id},
                        "refs": [path], "scope": scope, "summary": "核对后确认已删除：" + path,
                    }
                return False, None
            if read.get("ok"):
                expected = str(item.get("content_sha256") or "")
                digest = str(read.get("digest") or read.get("sha256") or "")
                content = read.get("content")
                content_digest = (hashlib.sha256(content.encode("utf-8")).hexdigest()
                                  if isinstance(content, str) else "")
                if not expected or digest == expected or content_digest == expected:
                    return True, {
                        "tool": tool,
                        "facts": {"project_id": project_id, "path": path, "digest": digest or expected},
                        "refs": [path], "scope": scope,
                        "summary": "核对后复用已写入工程文件：" + path,
                    }
            return False, None
        if tool in ("create_result", "run_selection_edc", "manage_view", "operate_control", "commit_result"):
            source_id = str(item.get("source_id") or "")
            before = {str(value) for value in (item.get("before_pages") or ())}
            workspace = getattr(self.runtime, "workspace", None)
            if workspace is None:
                return False, None
            try:
                pages = list(workspace.list_pages() or ())
            except Exception:
                pages = []
            new = []
            for page in pages:
                page_id = str(getattr(page, "page_id", "") or "")
                if not page_id or page_id in before:
                    continue
                if source_id and str(getattr(page, "source_id", "") or "") != source_id:
                    continue
                new.append(page_id)
            if new:
                return True, {
                    "tool": tool, "refs": new,
                    "facts": {"new_page_ids": new[:8], "source_id": source_id},
                    "scope": scope, "summary": "核对后复用已生成页面：" + new[0],
                }
            return False, None
        return False, None

    def _recover_intents(self) -> Tuple[List[str], List[str]]:
        """Recover side-effect intents recorded before an interruption."""
        recovered: List[str] = []
        unresolved: List[str] = []
        task = self.task
        if task is None or not isinstance(task.pending, list):
            return recovered, unresolved
        for item in list(task.pending):
            if not (isinstance(item, Mapping) and item.get("kind") == "intent"):
                continue
            ok, evidence = self._check_intent(item)
            if ok:
                try:
                    task.pending.remove(item)
                except ValueError:
                    pass
                if evidence:
                    self._add_evidence(evidence)
                    recovered.append(str(evidence.get("summary") or item.get("tool")))
                else:
                    recovered.append(str(item.get("tool")))
            else:
                label = item.get("filename") or item.get("path") or item.get("page_id") or item.get("tool")
                unresolved.append(str(item.get("tool") or "") + "：" + str(label or "") + " 待核对")
        self.session.task = task.to_dict()
        return recovered, unresolved

    def send(self, text: str, *, wait: bool = False, timeout: float = 5.0) -> Dict[str, Any]:
        if self._closed:
            return failure("stale_instance", message="Agent 控制器已关闭。")
        prompt_text = str(text or "").strip()
        if not prompt_text:
            return failure("invalid_arguments", field="text", message="消息不能为空。")
        view_text_resolved = False
        view_record = self._view_confirm
        if (isinstance(view_record, dict) and view_record.get("status") == "open"
                and self.task is not None and self.task.state not in _FINAL_TASK_STATES
                and not self._restorable_pending):
            if intent_module.is_negative_reply(prompt_text):
                self._resolve_view_confirm(False, via="text_declined", text=prompt_text)
                view_text_resolved = True
            elif intent_module.has_affirmative(prompt_text):
                self._resolve_view_confirm(True, via="text_affirmative")
                return _BoolDict(ok=True, handled="view_confirm", state=self.state,
                                 session_id=self.session_id)
            else:
                self._resolve_view_confirm(False, via="text_other", text=prompt_text)
                view_text_resolved = True
        conflict_record = self._conflict_hold
        if (isinstance(conflict_record, dict) and conflict_record.get("status") == "open"
                and self.task is not None and self.task.state not in _FINAL_TASK_STATES
                and not self._restorable_pending):
            option = self._conflict_option_from_text(prompt_text, str(conflict_record.get("action") or "ask"))
            if not option and prompt_text in ("wait", "apply", "skip", "decline", "继续", "跳过", "不执行", "等待"):
                option = prompt_text
            if option:
                resolved = self.resolve_conflict(str(conflict_record.get("card_id") or ""), option, text=prompt_text)
                payload = {"ok": bool(resolved.get("ok")), "handled": "conflict",
                           "state": self.state, "session_id": self.session_id}
                for key, value in dict(resolved).items():
                    payload.setdefault(key, value)
                return _BoolDict(payload)
        if self._handle_intent_text(prompt_text, allow_ambiguous=not view_text_resolved):
            return _BoolDict(ok=True, handled="intent", state=self.state, session_id=self.session_id,
                             turn=self._turn_index, work_mode=self.session.work_mode)
        if self._restorable_pending:
            self._notice("上次任务尚未完成，请先选择「继续」或「结束任务」。", "restore_pending")
            return failure("restore_pending", message="上次任务尚未完成，请先选择「继续」或「结束任务」。")
        if self.state == "waiting_plan" and self._held_call:
            held = self._held_call
            card_id = held.get("card_id")
            card = self.cards.get(card_id, {})
            if card.get("revise_requested"):
                self._record_intent_user(prompt_text)
                self._update_card(card_id, status="superseded", resolved=time.time())
                self._set_state("running")
                self._finish_call(held["call_id"], held["name"], held["args"],
                                  {"ok": True, "decision": "revise", "instruction": prompt_text,
                                   "message": "请按用户要求重新提交修改后的计划，等待批准。"})
                return _BoolDict(ok=True, handled="plan_revise", state=self.state)
        if self.state not in ("idle", "error"):
            if self._supplement_open_question(prompt_text):
                return _BoolDict(ok=True, handled="question_supplement", state=self.state,
                                 session_id=self.session_id)
            compact = prompt_text.replace(" ", "").replace("　", "")
            if (_PROGRESS_ONLY.match(compact) or _PROGRESS_ONLY.match(prompt_text)) and self.task is not None:
                self._record_entry({"kind": "assistant", "text": self._progress_answer()})
                return _BoolDict(ok=True, handled="progress", state=self.state,
                                 session_id=self.session_id)
            if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
                if len(self._queued_appends) >= 8:
                    self._notice("待处理的补充指令过多，请等待采纳或先停止任务。", "append_limit")
                    return failure("append_limit", message="待处理的补充指令过多。")
                entry = self._record_intent_user(prompt_text)
                entry["pending"] = True
                self._queued_appends.append({"text": prompt_text, "entry_id": entry.get("id")})
                return _BoolDict(ok=True, queued=True, state=self.state,
                                 session_id=self.session_id)
            return failure("busy", message="当前回合尚未结束，请先回答卡片或停止。")
        if self.state == "error":
            self._set_state("idle")
            self.last_error = ""
        if self.paused:
            return failure("paused", message="会话已暂停，请先恢复。")
        session = self.session
        limit = getattr(self.config, "session_tokens", 0)
        if isinstance(limit, int) and limit > 0 and int(session.tokens or 0) >= limit:
            self._record_notice("已达到本会话用量上限，请提高上限或新建会话。", code="budget_exceeded")
            return failure("budget_exceeded", message="已达到本会话用量上限。")
        if self.task is not None and self.task.state not in _FINAL_TASK_STATES and self._turn is not None:
            compact = prompt_text.replace(" ", "").replace("　", "")
            if _PROGRESS_ONLY.match(compact) or _PROGRESS_ONLY.match(prompt_text):
                self._record_entry({"kind": "assistant", "text": self._progress_answer()})
                return _BoolDict(ok=True, handled="progress", state=self.state,
                                 session_id=session.id)
        explicit = self._explicit_path_request(prompt_text) if self.builtin != "plan" else None
        if explicit == "authoring":
            session.work_mode = "authoring"
            self.work_mode = "authoring"
            self._save_session()
        elif explicit == "oneshot":
            self.oneshot = True
        try:
            settings = self.config.settings()
        except Rejected as exc:
            self.last_error = str(exc.code)
            self._record_notice("尚未配置可用的模型服务：" + str(exc.code), code=str(exc.code))
            self._set_state("error")
            return failure(str(exc.code), message="请先在设置中配置模型服务。")
        self._track_blank_view_user(prompt_text)
        self._turn_index += 1
        user_entry: Dict[str, Any] = {
            "kind": "user", "text": prompt_text, "id": "u-" + uuid.uuid4().hex[:12],
            "time": time.time(), "turn": self._turn_index,
        }
        if self.builtin:
            user_entry["builtin"] = self.builtin
        if self.skills:
            user_entry["skills"] = list(self.skills)
        self._record_entry(user_entry)
        if session.title in ("", "新对话"):
            session.title = auto_title(prompt_text)
            self._save_session()
        if explicit == "authoring":
            self._notice("已按你的明确要求进入插件制作。", "path_authoring")
        elif explicit == "oneshot":
            self._notice("已按你的明确要求选择一次性计算路径：不创建插件工程或 Skill。", "path_oneshot")
        try:
            self._begin_turn(prompt_text, settings)
            if explicit == "oneshot" and self.task is not None:
                self.task.usage["oneshot"] = 1
                self.task.decisions.append("用户明确要求：写一次性代码验证并返回结果")
            if explicit == "authoring" and self.task is not None:
                self.task.decisions.append("用户明确要求：切到插件制作")
        except Rejected as exc:
            self._handle_error(exc)
            if wait:
                self.wait_idle(timeout=timeout)
            return failure(str(exc.code), message=getattr(exc, "details", {}).get("message", str(exc)))
        if wait:
            self.wait_idle(timeout=timeout)
        return {"ok": True, "session_id": session.id, "turn": self._turn_index, "state": self.state,
                "work_mode": session.work_mode}

    def _begin_turn(self, prompt_text: str, settings: Any, *, resume: bool = False) -> None:
        session = self.session
        chosen = self._offered_tools()
        history = clean_history(list(session.messages or []))
        user_messages = self._user_messages(session)
        prompt = prompts.compose(
            session.work_mode,
            self.builtin,
            skills=self._selected_skills(),
            task=self.task.to_dict() if self.task is not None else session.task,
            tool_names=chosen.keys(),
            oneshot=self.oneshot,
            chat_only=bool(getattr(self.config, "chat_only", False)),
            project=self._project_summary(session),
            user_messages=user_messages,
            target_binding=self._target_binding(session),
        )
        directives = [item for item in self._pending_intent_directives if str(item).strip()]
        self._pending_intent_directives = []
        if directives:
            prompt += "\n\n用户指令（本轮适用）：\n" + "\n".join("- " + str(item) for item in directives)
        context = int(getattr(self.config, "context_tokens", 1_000_000) or 1_000_000)
        context = min(max(context, MIN_CONTEXT), MAX_CONTEXT)
        steps = int(getattr(self.config, "steps", 0) or 0)
        turn = Turn(
            settings,
            chosen,
            prompt_text,
            effort=self.effort,
            focus={
                "session_id": session.id,
                "work_mode": session.work_mode,
                "project_id": self._active_project_id(session),
                "target": session.target,
            },
            history=history,
            steps=steps,
            budget=0,
            context=context,
            instruction=prompt,
        )
        self._turn = turn
        self._user_text = prompt_text
        self._pending_batch = []
        self._pause_after_batch = False
        self._held_call = None
        self._current_call = None
        self._cancelled = False
        self.last_error = ""
        self._turn_started = time.time()
        self._stream_text = ""
        self._stream_reasoning = ""
        self._last_response = None
        self._deferred = None
        if not resume or self.task is None:
            self.task = TaskRecord(
                session_id=session.id,
                work_mode=session.work_mode,
                builtin=self.builtin,
                skills=list(self.skills),
                goal=prompt_text,
            )
            try:
                transition(self.task, TASK_RUNNING, "开始任务")
            except Exception:
                pass
        else:
            self.task.work_mode = session.work_mode
            self.task.builtin = self.builtin
            self.task.skills = list(self.skills)
            if self.task.state == PAUSED:
                try:
                    transition(self.task, TASK_RUNNING, "继续未完成的任务")
                except Exception:
                    pass
        if not isinstance(self.task.usage, dict):
            self.task.usage = {}
        self.task.usage.setdefault("requests", 0)
        self.task.usage.setdefault("corrections", 0)
        self.task.usage.setdefault("scope_version", 1)
        session.task = self.task.to_dict()
        self._save_session()
        try:
            session.prompts[turn.prompt_fingerprint] = prompt[: min(len(prompt), 16000)]
        except Exception:
            pass
        self._set_state("running")
        self._start_request()

    # ------------------------------------------------------------------ 网络/传输
    def _start_request(self) -> None:
        turn = self._turn
        if turn is None or self._cancelled:
            return
        transport = self.transport
        if transport is None:
            from .deepseek import stream as transport
        holder: Dict[str, Any] = {}

        def _on_delta(name: str, delta: str) -> None:
            try:
                self._delta_queue.put((str(name), str(delta)))
            except Exception:
                pass

        def _worker() -> None:
            try:
                started = time.time()
                holder["response"] = turn.request(on_delta=_on_delta, transport=transport)
                holder["duration"] = time.time() - started
            except Exception as exc:  # noqa: BLE001 - 交给 tick 转为结构化回执
                holder["error"] = exc
            finally:
                self._queue.put(holder)

        thread = threading.Thread(target=_worker, name="bandscope-agent-request", daemon=True)
        self._worker = thread
        self._set_state("running")
        thread.start()

    def _pump_deltas(self) -> None:
        while True:
            try:
                name, delta = self._delta_queue.get_nowait()
            except queue.Empty:
                break
            if name == "reasoning_content":
                self._stream_reasoning += delta
            else:
                self._stream_text += delta
            self._emit("delta", {"kind": name, "text": delta})
        self._pump_deferred()
        self._pump_conflict_wait()

    def tick(self) -> None:
        if self._closed:
            return
        self._pump_deltas()
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        self._worker = None
        if self._cancelled:
            return
        if "error" in result:
            self._handle_error(result["error"])
            return
        turn = self._turn
        if turn is None:
            return
        self._last_response = result.get("response")
        try:
            text = turn.receive(result.get("response"))
        except Rejected as exc:
            self._handle_error(exc)
            return
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)
            return
        if text is not None:
            self._finish_reply(text)
            return
        batch = turn.hold_batch()
        self._pending_batch = [(str(cid), str(name), dict(args)) for cid, name, args in batch]
        if not self._pending_batch:
            if self._pause_after_batch:
                self._pause_after_batch = False
                self._close_turn(assistant_text=None, state="idle")
                self._set_state("idle")
                return
            self._start_request()
            return
        self._continue_batch()

    def _handle_error(self, exc: Exception) -> None:
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        details = getattr(exc, "details", None)
        message = ""
        if isinstance(details, Mapping):
            message = str(details.get("message") or details.get("reason") or "")
        self.last_error = code
        if code in ("declined", "revoked", "cancelled", "plan_declined", "image_declined",
                    "not_authorized"):
            # 用户拒绝/停止与授权拒绝类结果：回合正常收尾，不进入错误红态。
            text = "已取消或拒绝该操作。" if not message else message
            self._record_notice(text, code=code)
            self._close_turn(assistant_text=None, state="idle")
            self._set_state("idle")
            return
        text = f"请求未完成：{code}" + (f"（{message}）" if message else "")
        self._record_notice(text, code=code)
        self._close_turn(assistant_text=None, state="error")
        self._set_state("error")
        self._pet("error")

    def _close_turn(self, assistant_text: Optional[str], state: str = "idle") -> None:
        turn = self._turn
        session = self.session
        if assistant_text:
            self._record_entry({"kind": "assistant", "text": str(assistant_text)[:200000]})
        if turn is not None:
            try:
                report = turn.report()
                session.turns.append(report)
                session.tokens = int(session.tokens) + int(turn.tokens or 0)
                session.context_tokens = int(turn.used or 0)
                if self.task is not None:
                    usage = self.task.usage if isinstance(self.task.usage, dict) else {}
                    usage["requests"] = int(usage.get("requests", 0) or 0) + len(report.get("requests") or [])
                    usage["tokens"] = int(session.tokens or 0)
                    self.task.usage = usage
                    self.task.segments = int(self.task.segments or 0) + 1
                    session.task = self.task.to_dict()
            except Exception:
                pass
            try:
                session.messages = clean_history(list(turn.messages[1:]))
            except Exception:
                pass
        self._save_session()
        self._turn = None
        self._pending_batch = []
        self._pause_after_batch = False
        self._held_call = None
        self._current_call = None
        self._cancelled = False
        self._stream_text = ""
        self._stream_reasoning = ""
        self._emit("turn_finished", {"state": state})

    def _reasoning_from_response(self) -> str:
        response = self._last_response
        try:
            message = response["choices"][0].get("message") or {}
            value = message.get("reasoning_content")
            if isinstance(value, str):
                return value
        except Exception:
            pass
        return ""

    def _verify_turn_outcomes(self) -> Dict[str, Any]:
        """核对本轮写入产物是否真实存在于实时工作区与选区状态（普通对话与目标模式共用）。"""
        checked: List[Dict[str, Any]] = []
        mismatches: List[Dict[str, Any]] = []
        workspace = getattr(self.runtime, "workspace", None)
        entries = list(self.session.entries or ())
        turn_id = getattr(self, "_turn_index", None)
        for entry in entries:
            if not isinstance(entry, Mapping) or entry.get("kind") != "tool":
                continue
            if turn_id is not None and entry.get("turn") not in (turn_id, None):
                continue
            result = entry.get("result")
            if not isinstance(result, Mapping) or not result.get("ok"):
                continue
            inner = result.get("result") if isinstance(result.get("result"), Mapping) else result
            created_pid = inner.get("result_page_id") or (
                inner.get("page_id") if entry.get("name") in ("create_result", "commit_result") else None
            )
            if created_pid and workspace is not None:
                exists = workspace.get_page(str(created_pid)) is not None
                checked.append({"kind": "page", "page_id": str(created_pid), "exists": exists})
                if not exists:
                    mismatches.append({"kind": "page_missing", "page_id": str(created_pid), "tool": entry.get("name")})
            sel_ids = inner.get("selection_ids")
            if sel_ids is None and inner.get("selection_id") is not None:
                sel_ids = [inner.get("selection_id")]
            sel_pid = inner.get("page_id")
            if sel_ids and sel_pid and hasattr(self.runtime, "_live_page_state"):
                live = self.runtime._live_page_state(str(sel_pid))
                live_ids = set(str(x) for x in (live.get("selection_ids") or ()))
                missing_ids = [str(sid) for sid in sel_ids if str(sid) not in live_ids]
                checked.append({"kind": "selections", "page_id": str(sel_pid), "expected": [str(s) for s in sel_ids], "missing": missing_ids})
                if missing_ids:
                    mismatches.append({"kind": "selection_missing", "page_id": str(sel_pid), "missing_ids": missing_ids, "tool": entry.get("name")})
        report = {"verified": not mismatches, "checked": checked, "mismatches": mismatches}
        self.last_verification = report
        if mismatches:
            self._notice("写后核对发现实际产物与回执不一致，请重新查证。", "verification_mismatch")
            self._record_error("verification", {"error_code": "verification_mismatch", "mismatches": mismatches})
        return report

    def _finish_reply(self, text: str) -> None:
        reasoning = (self._stream_reasoning or self._reasoning_from_response()).strip()
        if reasoning:
            self._record_entry({"kind": "reasoning", "text": reasoning[:200000]})
        verification = self._verify_turn_outcomes()
        if self.task is not None and self.task.builtin == "goal":
            self._evaluate_goal_reply_text(str(text), verification=verification)
        self._close_turn(assistant_text=text, state="idle")
        self._set_state("idle")
        self._start_queued_turn()

    # ------------------------------------------------------------------ 批处理
    def _execute_tool(self, name: str, args: Mapping[str, Any], *, override_conflict: bool = False) -> Dict[str, Any]:
        """顶层工具调用：由控制器记录带 call_id/耗时的条目，避免运行时重复写。"""
        intent_id = self._before_side_effect(name, args)
        previous = getattr(self.runtime, "_suppress_tool_record", False)
        self.runtime._suppress_tool_record = True
        result: Any = None
        try:
            result = self.runtime.execute_tool(name, args, session_id=self.session_id,
                                               conflict_override=bool(override_conflict))
        except Rejected as exc:
            result = exc.receipt()
        except Exception as exc:  # noqa: BLE001
            result = failure("action_failed", message=str(exc)[:300], executed=False)
        finally:
            self.runtime._suppress_tool_record = previous
            try:
                self._clear_intent(intent_id, result, name, args)
            except Exception:
                pass
        return dict(result) if isinstance(result, Mapping) else {}

    def _continue_batch(self) -> None:
        if self._closed or self._cancelled:
            return
        if self.state in ("waiting_permission", "waiting_question", "waiting_plan"):
            return
        if not self._pending_batch:
            if self._pause_after_batch:
                self._pause_after_batch = False
                self._close_turn(assistant_text=None, state="idle")
                self._set_state("idle")
                return
            self._start_request()
            return
        call_id, name, args = self._pending_batch.pop(0)
        self._current_call = (call_id, name, args)
        self._last_call_started = time.time()
        session = self.session
        if self.plan_pending and name not in _READ_ONLY_DURING_PLAN:
            result = failure(
                "plan_pending",
                message="计划尚未确认，只允许只读工具；请先让用户在计划卡上决定。",
                executed=False,
            )
            self._finish_call(call_id, name, args, result)
            return
        blocked_step = intent_module.cancelled_step_for_tool(self._cancelled_steps, name, args)
        if blocked_step:
            result = failure(
                "skipped", executed=False,
                message=f"用户取消了「{blocked_step}」这一步，已跳过。",
                next_action="已跳过这一步；请继续其余步骤，不要重复它。",
            )
            self._finish_call(call_id, name, args, result)
            return
        if self._turn is not None:
            admitted_error = self._turn.admission_result(call_id)
            if admitted_error is not None:
                self._process_tool_result(call_id, name, args, admitted_error)
                return
        if name in _DEFERRED_TOOLS and getattr(self.runtime, "jobs", None) is not None:
            if self._begin_deferred_call(call_id, name, args):
                return
        result = self._execute_tool(name, args)
        self._process_tool_result(call_id, name, args, result)

    def _process_tool_result(self, call_id: str, name: str, args: Mapping[str, Any],
                             result: Mapping[str, Any]) -> None:
        result = dict(result) if isinstance(result, Mapping) else {}
        if not isinstance(result.get("ok"), bool):
            result["ok"] = not bool(result.get("error_code"))
        if (str(result.get("error_code") or "") in ("conflict", "conflict_hold")
                and str(result.get("conflict_action") or result.get("action") or "")
                in ("pause_ask", "ask", "fork_draft")):
            self._open_conflict_card(call_id, name, args, result)
            return
        # CHOICE / 交互工具：交宿主处理，模型不能替用户决定。
        if result.get("requires_user_choice") or name in (
            "ask_user", "present_plan", "update_goal", "propose_skill", "request_install_project"
        ):
            self._handle_interaction(call_id, name, args, result)
            return
        if result.get("requires_ui_confirm"):
            op_class = str((result.get("decision") or {}).get("op_class") or result.get("op_class") or "")
            if op_class in ("install", "replace_core_provider"):
                result = failure(
                    "confirmation_required",
                    requires_ui_confirm=True,
                    message="安装插件或切换核心服务提供者只能由用户在界面上确认，模型不能执行。",
                )
                self._finish_call(call_id, name, args, result)
                return
            self._open_permission_card(call_id, name, args, result)
            return
        self._finish_call(call_id, name, args, result)

    def _finish_call(self, call_id: str, name: str, args: Mapping[str, Any],
                     result: Mapping[str, Any], *, duration: float = 0.0) -> None:
        duration = duration or max(0.0, time.time() - self._last_call_started)
        turn = self._turn
        settlement_error = None
        if turn is not None:
            try:
                turn.settle(call_id, name, args, dict(result), session=_TurnAdapter(self))
            except Exception as exc:
                settlement_error = exc
        session = self.session
        entry = tool_entry(
            name, args, dict(result),
            summary=self._tool_summary(name, result),
            time=time.time(), call_id=call_id, duration=duration, turn=self._turn_index,
        )
        self._record_entry(entry)
        if settlement_error is not None:
            self._handle_error(settlement_error)
            return
        if turn is not None:
            try:
                session.messages = clean_history(list(turn.messages[1:]))
                session.tokens = max(int(session.tokens or 0), int(turn.tokens or 0))
                session.context_tokens = int(turn.used or 0)
            except Exception:
                pass
            self._save_session()
        if name not in ("ask_user", "present_plan", "update_goal", "propose_skill", "request_install_project"):
            self._record_tool_result(name, args, result)
        self._maybe_plugin_card(name, args, result)
        self._current_call = None
        self._held_call = None
        self._continue_batch()

    def _tool_summary(self, name: str, result: Mapping[str, Any]) -> str:
        if not result.get("ok"):
            code = str(result.get("error_code") or result.get("code") or "error")
            message = str(result.get("message") or "")
            return (f"{name}: {code} {message}")[:_SUMMARY_LIMIT]
        for key in ("message", "summary"):
            if result.get(key):
                return str(result[key])[:_SUMMARY_LIMIT]
        parts = []
        for key in ("page_id", "result_id", "image_id", "tool_id", "project_id", "filename", "operation", "count"):
            if key in result and result[key] not in (None, ""):
                parts.append(f"{key}={result[key]}")
        return (f"{name}: " + "，".join(parts))[:_SUMMARY_LIMIT] if parts else name

    # ------------------------------------------------------------------ 目标证据核对
    @staticmethod
    def _digest_value(value: Any) -> str:
        try:
            return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception:
            return repr(value)

    def _current_evidence(self, scope: Optional[int] = None) -> List[Dict[str, Any]]:
        task = self.task
        if task is None:
            return []
        if scope is None:
            try:
                scope = int((task.usage or {}).get("scope_version", 1) or 1)
            except Exception:
                scope = 1
        return [item for item in task.evidence
                if isinstance(item, dict) and int(item.get("scope", 0) or 0) == scope]

    def _add_evidence(self, item: Dict[str, Any]) -> bool:
        task = self.task
        if task is None or not isinstance(item, dict):
            return False
        safe = _safe_json(item)
        signature = self._digest_value({k: v for k, v in safe.items()
                                        if k not in ("time", "call_id", "request_id")})
        for existing in task.evidence:
            if not isinstance(existing, dict):
                continue
            if self._digest_value({k: v for k, v in existing.items()
                                   if k not in ("time", "call_id", "request_id")}) == signature:
                return False
        task.evidence.append(safe)
        if len(task.evidence) > 96:
            del task.evidence[:-96]
        return True

    def _record_error(self, tool: str, details: Mapping[str, Any]) -> None:
        task = self.task
        if task is None or not isinstance(details, Mapping):
            return
        err = dict(details)
        err.setdefault("tool", str(tool or ""))
        err.setdefault("scope", int((task.usage or {}).get("scope_version", 1) or 1))
        err = _safe_json(err)
        signature = self._digest_value({k: v for k, v in err.items()
                                        if k not in ("time", "call_id", "request_id", "updated")})
        for existing in task.errors:
            if not isinstance(existing, dict):
                continue
            if self._digest_value({k: v for k, v in existing.items()
                                   if k not in ("time", "call_id", "request_id", "updated")}) == signature:
                return
        task.errors.append(err)
        if len(task.errors) > 48:
            del task.errors[:-48]
        if isinstance(task.usage, dict):
            task.usage["corrections"] = int(task.usage.get("corrections", 0) or 0) + 1

    def _receipt_facts(self, raw: Any) -> Dict[str, Any]:
        facts: Dict[str, Any] = {}
        if not isinstance(raw, Mapping):
            return facts
        for key in ("result_page_id", "page_id", "result_id", "image_id", "filename", "kind",
                    "fmt", "verified", "view_count", "curve_count", "zoomed", "status",
                    "version", "digest", "content_digest", "installed_version"):
            value = raw.get(key)
            if isinstance(value, (str, int, float, bool)):
                if isinstance(value, str) and len(value) > 300:
                    continue
                facts[key] = value
        frames = raw.get("frame_indices")
        if isinstance(frames, (list, tuple)):
            values = [int(x) for x in frames if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if len(values) == 2:
                low, high = min(values), max(values)
                facts["frame_range"] = [low, high]
                facts["frame_count"] = max(0, high - low + 1)
            elif values:
                facts["frame_count"] = len(values)
                facts["frames"] = values[:64]
        selections = raw.get("selection_ids")
        if isinstance(selections, (list, tuple)):
            facts["selection_count"] = len(selections)
            facts["selection_ids"] = [str(x) for x in selections[:32]]
        curves = raw.get("curves")
        if isinstance(curves, list):
            facts["curve_count"] = len(curves)
        panels = raw.get("panels")
        if isinstance(panels, list):
            facts["panel_count"] = len(panels)
        shape = raw.get("shape")
        if isinstance(shape, (list, tuple)):
            facts["shape"] = [int(x) for x in shape[:8]
                              if isinstance(x, (int, float)) and not isinstance(x, bool)]
        measured = raw.get("measured")
        if isinstance(measured, Mapping):
            for key in ("operation", "total", "mean", "count", "valid"):
                value = measured.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    facts["measured_" + key] = round(value, 6) if isinstance(value, float) else value
                elif isinstance(value, str) and len(value) <= 120:
                    facts["measured_" + key] = value
        summary = raw.get("summary")
        if isinstance(summary, str) and summary.strip():
            facts["summary"] = summary.strip()[:200]
        return facts

    @staticmethod
    def _receipt_refs(raw: Any, args: Any) -> List[str]:
        refs: List[str] = []
        args = args if isinstance(args, Mapping) else {}
        if isinstance(raw, Mapping):
            for key in ("result_page_id", "page_id", "result_id", "image_id", "filename", "project_id"):
                value = raw.get(key)
                if isinstance(value, str) and value and value not in refs:
                    refs.append(value)
            for item in raw.get("artifacts") or ():
                ref = str(item.get("ref") or "") if isinstance(item, Mapping) else str(item or "")
                if ref and ref not in refs:
                    refs.append(ref)
        value = args.get("project_id")
        if isinstance(value, str) and value and value not in refs:
            refs.append(value)
        return refs[:32]

    def _export_directory(self) -> Optional[Path]:
        for candidate in (
            getattr(self.runtime, "export_dir", None),
            getattr(self.config, "directory", None)
        ):
            if candidate:
                return Path(str(candidate))
        getter = getattr(self.config, "export_directory", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:
                value = ""
            if value:
                return Path(str(value))
        return None

    def _record_tool_result(self, name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        task = self.task
        if task is None or not isinstance(result, Mapping):
            return
        scope = int((task.usage or {}).get("scope_version", 1) or 1)
        if result.get("ok"):
            facts = self._receipt_facts(result)
            refs = self._receipt_refs(result, args)
            item: Dict[str, Any] = {
                "tool": str(name), "facts": facts, "refs": refs, "scope": scope,
            }
            summary = result.get("summary")
            if isinstance(summary, str) and summary.strip():
                item["summary"] = summary.strip()[:200]
            filename = result.get("filename")
            if isinstance(filename, str) and filename and name in ("export_1d", "export_map"):
                directory = self._export_directory()
                if directory is not None:
                    path = directory / filename
                    try:
                        if path.is_file():
                            digest = _sha256_file(path)
                            facts["file_size"] = path.stat().st_size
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
                        "load_project", "reload_project") and isinstance(args, Mapping):
                project_id = str(args.get("project_id") or "")
                if project_id:
                    summary_info = self.runtime.projects.summary(project_id)
                    digest = str(summary_info.get("digest") or summary_info.get("content_sha256") or summary_info.get("content_digest") or "")
                    if digest:
                        facts["project_digest"] = digest
                        if isinstance(task.usage, dict):
                            task.usage["project_digest"] = digest
                            task.usage["project_version"] = summary_info.get("version", "")
                    if name in ("write_project_file", "delete_project_file"):
                        path_value = args.get("path")
                        if isinstance(path_value, str) and path_value and path_value not in item["refs"]:
                            item["refs"].append(path_value)
            self._add_evidence(item)
            self.session.task = task.to_dict()
            return
        code = str(result.get("error_code") or "")
        if code in _NO_RECORD_ERROR_CODES:
            return
        err: Dict[str, Any] = {"tool": str(name), "error_code": code[:64], "scope": scope}
        reason = result.get("reason") or result.get("field") or ""
        if reason:
            err["reason"] = str(reason)[:120]
        self._record_error(name, err)
        self.session.task = task.to_dict()

    def _evidence_supported(self, evidence: Any, items: Sequence[Mapping[str, Any]]) -> bool:
        text = str(evidence or "").strip()
        if not text:
            return False
        normalized = re.sub(r"[\s，。,.；;：:！!、\-–—()（）\[\]【】\"'“”‘’]+", "", text).lower()
        if normalized in _FORBIDDEN_EVIDENCE:
            return False
        pieces = [p for p in re.split(r"[，。,.；;、\s]+", text) if p.strip()]
        if pieces and all(re.sub(r"\s+", "", p).lower() in _FORBIDDEN_EVIDENCE for p in pieces):
            return False
        facts_corpus: List[Any] = []
        refs_all: List[str] = []
        summaries: List[str] = []
        numbers = set()

        def collect(value: Any) -> None:
            if isinstance(value, Mapping):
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

        for item in items or ():
            if not isinstance(item, Mapping):
                continue
            facts = item.get("facts")
            if isinstance(facts, Mapping):
                facts_corpus.append(facts)
                collect(facts)
            refs = item.get("refs")
            if isinstance(refs, (list, tuple)):
                for ref in refs:
                    ref_text = str(ref)
                    refs_all.append(ref_text)
            if item.get("ref"):
                refs_all.append(str(item.get("ref")))
            if item.get("digest"):
                facts_corpus.append({"digest": item.get("digest")})
                collect(item.get("digest"))
            if item.get("summary"):
                summaries.append(str(item.get("summary")))
        # 尚无任何可核对回执时，不因「无来源」拒绝前期声明；一旦有回执则要求可追溯。
        if not facts_corpus and not refs_all and not summaries:
            return True
        corpus = {"facts": facts_corpus, "refs": refs_all, "summaries": summaries}
        corpus_text = json.dumps(corpus, ensure_ascii=False, sort_keys=True, default=str).lower()
        ref_tokens = re.findall(r"[0-9a-f]{12,}|[\w\-]+\.(?:csv|pdf|npz|json)|plugin:[a-z0-9_:-]+", text, re.I)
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

    def _goal_artifacts(self) -> List[Dict[str, str]]:
        items: List[Dict[str, str]] = []
        seen = set()
        if self.task is None:
            return items

        def add(kind: str, ref: Any, label: Any = "") -> None:
            value = str(ref or "")
            if not value:
                return
            key = (kind, value)
            if key in seen:
                return
            seen.add(key)
            items.append({"kind": kind, "ref": value, "label": str(label or value)})

        for ev in self.task.evidence:
            if not isinstance(ev, Mapping):
                continue
            if ev.get("kind") == "file" and ev.get("ref"):
                add("file", ev.get("ref"), ev.get("ref"))
            for ref in ev.get("refs") or ():
                if not isinstance(ref, str) or not ref:
                    continue
                if any(ref.lower().endswith(ext) for ext in (".csv", ".pdf", ".npz")):
                    add("file", ref, ref)
                elif ref.startswith("plugin:") or ref == self.session.project_id:
                    add("plugin", ref, ref)
                else:
                    add("result", ref, ref)
        if self.session.project_id:
            add("plugin", self.session.project_id, self.session.project_id)
        return items[:16]

    def _update_goal_card(self, status: str, criteria: List[Criterion], reason: str,
                          rejected: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        usage = {
            "tokens": int(self.session.tokens or 0),
            "context_tokens": int(self.session.context_tokens or 0),
            "requests": int((self.task.usage or {}).get("requests", 0) or 0) if self.task else 0,
            "segments": int(self.task.segments or 0) if self.task else 0,
        }
        existing = next((card for card in self.cards.values()
                         if isinstance(card, Mapping) and card.get("kind") == "goal"), None)
        card_id = str(existing.get("card_id")) if existing else _card_id("goal")
        data = {
            "kind": "goal",
            "card_id": card_id,
            "goal": self.task.goal if self.task is not None else "",
            "status": status,
            "criteria": [item.to_dict() for item in criteria],
            "reason": reason,
            "rejected": list(rejected or []),
            "usage": usage,
            "artifacts": self._goal_artifacts(),
        }
        if existing is not None:
            return self._update_card(card_id, **{k: v for k, v in data.items() if k != "card_id"}) or data
        return self._record_card(data)

    def _finish_goal_call(self, call_id: str, name: str, args: Mapping[str, Any],
                          receipt: Mapping[str, Any]) -> Dict[str, Any]:
        self._finish_call(call_id, name, args, receipt)
        return dict(receipt)

    def _handle_update_goal(self, call_id: str, name: str, args: Mapping[str, Any]) -> None:
        if self.task is None:
            self.task = TaskRecord(session_id=self.session_id, work_mode=self.session.work_mode,
                                   builtin=self.builtin or "goal")
            self.task.goal = self.task.goal or self._user_text or ""
        task = self.task
        old = [item for item in task.criteria if isinstance(item, Criterion)]
        specs = [item for item in (args.get("criteria") or ()) if isinstance(item, Mapping)]
        spec_by_id = {str(item.get("id")): item for item in specs}
        narrowing = []
        for criterion in old:
            spec = spec_by_id.get(criterion.id)
            if spec is None or str(spec.get("text") or "").strip() != criterion.text:
                narrowing.append(criterion.id)
        if narrowing:
            receipt = failure("criteria_narrowed", executed=False, criteria_ids=narrowing,
                              next_action="不得删除或改写原有验收条件；未经用户同意不得缩减范围。")
            self._record_error("update_goal", {"error_code": "criteria_narrowed",
                                               "criteria": narrowing[:8]})
            self._finish_goal_call(call_id, name, args, receipt)
            return
        current_items = self._current_evidence()
        new_criteria: List[Criterion] = []
        rejected: List[Dict[str, Any]] = []
        for spec in specs:
            cid = str(spec.get("id") or "").strip()
            text = str(spec.get("text") or "").strip()
            if not cid or not text:
                continue
            state = str(spec.get("state") or PENDING)
            if state not in (PENDING, PASSED, "failed", BLOCKED_CRITERION):
                state = PENDING
            evidence = str(spec.get("evidence") or "").strip()
            if state == PASSED and not self._evidence_supported(evidence, current_items):
                rejected.append({"id": cid, "reason": "unsupported_evidence" if evidence else "missing_evidence"})
                state = PENDING
                evidence = ""
                self._record_error("update_goal", {"error_code": "evidence_rejected", "criterion": cid})
            new_criteria.append(Criterion(cid, text, state, evidence))
        task.criteria = new_criteria
        status = str(args.get("status") or "continue")
        reason = str(args.get("reason") or "").strip()
        all_passed = bool(new_criteria) and all(item.state == PASSED for item in new_criteria)
        blocked_any = any(item.state == BLOCKED_CRITERION for item in new_criteria)
        host_status = status
        if status == "complete" and not all_passed:
            host_status = "continue"
        if status == "blocked" or (blocked_any and status != "complete"):
            host_status = "blocked"
        task.reason = reason[:2000]
        if host_status == "complete" and all_passed:
            try:
                transition(task, DONE, "全部验收条件通过")
            except Exception:
                pass
        elif host_status == "blocked":
            try:
                transition(task, BLOCKED, reason or "目标受阻")
            except Exception:
                pass
        self.session.task = task.to_dict()
        receipt: Dict[str, Any] = {
            "ok": True, "accepted": True, "status": host_status, "requested_status": status,
            "criteria": [item.to_dict() for item in new_criteria],
            "rejected": rejected, "reason": reason,
        }
        if rejected:
            receipt["host_note"] = "部分条件因依据不足保留为 pending；请补充可核验回执，不能把文字总结当作通过。"
            receipt["summary"] = "部分验收条件缺少可核验依据"
            self._notice("部分验收条件缺少可核验依据，已保留为待处理。", "evidence_rejected")
        else:
            receipt["summary"] = "已记录目标条件：通过 %d/%d" % (
                sum(1 for item in new_criteria if item.state == PASSED), len(new_criteria))
        self._update_goal_card(host_status, new_criteria, reason, rejected)
        self._finish_goal_call(call_id, name, args, receipt)

    def _evaluate_goal_reply_text(self, text: str, *, verification: Optional[Mapping[str, Any]] = None) -> None:
        task = self.task
        if task is None or not isinstance(task.criteria, list):
            return
        items = self._current_evidence()
        has_mismatch = bool(isinstance(verification, Mapping) and verification.get("mismatches"))
        downgraded: List[str] = []
        criteria: List[Criterion] = []
        for item in task.criteria:
            if not isinstance(item, Criterion):
                continue
            if item.state == PASSED and (has_mismatch or not self._evidence_supported(item.evidence, items)):
                item.state = PENDING
                item.evidence = ""
                downgraded.append(item.id)
            criteria.append(item)
        if not downgraded:
            return
        self._notice("部分验收条件缺少可核验依据，已保留为待处理：" + "、".join(downgraded[:6]),
                     "evidence_rejected")
        self._record_error("update_goal", {"error_code": "evidence_rejected", "criteria": downgraded[:8]})
        task.criteria = criteria
        self.session.task = task.to_dict()
        if self._goal_card_id or any(isinstance(c, Mapping) and c.get("kind") == "goal" for c in self.cards.values()):
            self._update_goal_card(str(task.state or "running"), criteria, str(task.reason or ""))
        self._save_session()

    # ------------------------------------------------------------------ 交互卡
    def _handle_interaction(self, call_id: str, name: str, args: Mapping[str, Any],
                            result: Mapping[str, Any]) -> None:
        if name == "ask_user":
            questions = list(args.get("questions") or ())
            if not questions:
                self._finish_call(call_id, name, args, failure("invalid_arguments", field="questions"))
                return
            card = self._record_card({
                "kind": "question",
                "card_id": _card_id("question"),
                "call_id": call_id,
                "questions": _safe_json(questions),
                "status": "open",
            })
            self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
            self._set_state("waiting_question")
            return
        if name == "present_plan":
            plan = {
                "goal": str(args.get("goal") or ""),
                "deliverables": list(args.get("deliverables") or ()),
                "scope": str(args.get("scope") or ""),
                "excluded": list(args.get("excluded") or ()),
                "choices": list(args.get("choices") or ()),
                "assumptions": list(args.get("assumptions") or ()),
                "steps": _safe_json(list(args.get("steps") or ())),
                "changes": list(args.get("changes") or ()),
                "verification": str(args.get("verification") or ""),
            }
            self.plan = plan
            self.plan_pending = True
            card = self._record_card({
                "kind": "plan",
                "card_id": _card_id("plan"),
                "call_id": call_id,
                "version": 1 + max((int(c.get("version", 0)) for c in self.cards.values()
                                    if c.get("kind") == "plan" and c.get("revise_requested")), default=0),
                "plan": plan,
                "status": "open",
            })
            self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
            self._set_state("waiting_plan")
            return
        if name == "update_goal":
            self._handle_update_goal(call_id, name, args)
            return
        if name == "propose_skill":
            card = self._record_card({
                "kind": "skill",
                "card_id": _card_id("skill"),
                "source_message_id": str(args.get("source_message_id") or ""),
                "name": str(args.get("name") or ""),
                "summary": str(args.get("summary") or ""),
                "body": str(args.get("body") or ""),
                "status": "open",
                "editable": True,
            })
            receipt = {
                "ok": True,
                "card_id": card["card_id"],
                "saved": False,
                "message": "Skill 预览卡已展示，等待用户确认保存。",
            }
            self._finish_call(call_id, name, args, receipt)
            return
        if name == "request_install_project":
            self._handle_request_install_project(call_id, name, args)
            return
        self._finish_call(call_id, name, args, failure("declined", message="该交互必须由用户本人决定。"))

    # ------------------------------------------------------------------ 权限卡
    def _open_permission_card(self, call_id: str, name: str, args: Mapping[str, Any],
                              result: Mapping[str, Any]) -> None:
        decision = result.get("decision") if isinstance(result.get("decision"), Mapping) else {}
        op_class = str(decision.get("op_class") or result.get("op_class") or "")
        card = self._record_card({
            "kind": "permission",
            "card_id": _card_id("permission"),
            "call_id": call_id,
            "tool": name,
            "args": _safe_json(dict(args)),
            "op_class": op_class,
            "level": str(decision.get("level") or ""),
            "message": str(result.get("message") or decision.get("message") or "该操作需要你的确认。"),
            "status": "open",
        })
        self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
        self._set_state("waiting_permission")

    def approve_permission(self, card_id: str) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "permission" or card.get("status") != "open":
            return failure("not_found", message="权限卡不存在或已处理。")
        held = self._held_call
        if held is None or held.get("card_id") != card_id:
            return failure("not_found", message="当前没有等待批准的调用。")
        previous = self.runtime.confirm_callback
        self.runtime.confirm_callback = lambda _prompt: True
        try:
            result = self._execute_tool(held["name"], held["args"])
        finally:
            self.runtime.confirm_callback = previous
        result = dict(result)
        self._update_card(card_id, status="approved", resolved=time.time())
        self._record_entry({
            "kind": "approval", "name": held["name"], "args": _safe_json(held["args"]),
            "approved": True, "actor": "agent", "time": time.time(), "turn": self._turn_index,
        })
        self._set_state("running")
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    def decline_permission(self, card_id: str) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "permission" or card.get("status") != "open":
            return failure("not_found", message="权限卡不存在或已处理。")
        held = self._held_call
        if held is None or held.get("card_id") != card_id:
            return failure("not_found", message="当前没有等待批准的调用。")
        result = failure("declined", message="用户拒绝了该操作。", executed=False)
        self._update_card(card_id, status="declined", resolved=time.time())
        self._record_entry({
            "kind": "approval", "name": held["name"], "args": _safe_json(held["args"]),
            "approved": False, "actor": "agent", "time": time.time(), "turn": self._turn_index,
        })
        self._set_state("running")
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    # ------------------------------------------------------------------ 提问卡
    def answer_question(self, card_id: str, answers: Mapping[str, Any]) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "question" or card.get("status") != "open":
            return failure("not_found", message="提问卡不存在或已回答。")
        held = self._held_call
        if held is None or held.get("card_id") != card_id:
            return failure("not_found", message="当前没有等待回答的提问。")
        questions = card.get("questions") or []
        submitted: Dict[str, List[str]] = {}
        for question in questions:
            qid = str(question.get("id") or "")
            raw = answers.get(qid) if isinstance(answers, Mapping) else None
            values: List[str] = []
            if isinstance(raw, (list, tuple)):
                values = [str(item) for item in raw if str(item).strip()]
            elif isinstance(raw, Mapping):
                values = [str(item) for item in (raw.get("values") or raw.get("selection") or raw.get("selected") or []) if str(item).strip()]
                text = raw.get("text")
                if isinstance(text, str) and text.strip():
                    values.append(text.strip())
            elif raw is not None and str(raw).strip():
                values = [str(raw).strip()]
            options = [str(option.get("id") or "") for option in (question.get("options") or []) if isinstance(option, Mapping)]
            allow_text = bool(question.get("allow_text"))
            selected = [item for item in values if item in options]
            texts = [item for item in values if item not in options]
            if texts and not allow_text:
                return failure("invalid_arguments", field=qid, message="该问题不允许自由文本回答。")
            if question.get("selection") == "single" and len(selected) > 1:
                return failure("invalid_arguments", field=qid, message="单选题只能选择一个选项。")
            if not selected and not texts:
                return failure("invalid_arguments", field=qid, message="该问题尚未回答。")
            submitted[qid] = selected + texts
        result = {"ok": True, "answers": submitted, "questions": _safe_json(questions),
                  "message": "已收到用户回答。"}
        self._update_card(card_id, status="answered", answers=_safe_json(submitted), resolved=time.time())
        self._set_state("running")
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    def decline_question(self, card_id: str) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "question" or card.get("status") != "open":
            return failure("not_found", message="提问卡不存在或已回答。")
        held = self._held_call
        if held is None or held.get("card_id") != card_id:
            return failure("not_found", message="当前没有等待回答的提问。")
        self._update_card(card_id, status="declined", resolved=time.time())
        self._set_state("running")
        self._finish_call(held["call_id"], held["name"], held["args"],
                          failure("declined", message="用户取消了回答。", executed=False))
        return {"ok": True, "declined": True}

    # ------------------------------------------------------------------ 计划卡
    def plan_action(self, card_id: str, version: int, action: str,
                    edits: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "plan" or card.get("status") != "open":
            return failure("not_found", message="计划卡不存在或已处理。")
        if int(version) != int(card.get("version") or 1):
            return failure("stale_plan", message="计划版本已变化，请刷新后再操作。")
        normalized = str(action or "").strip().lower()
        if normalized == "revise" and not edits:
            card["revise_requested"] = True
            self._notice("请直接在对话中说明需要修改的内容，计划会更新为新的版本。", "plan_revise")
            return {"ok": True, "revise_requested": True}
        if normalized in ("edit", "revise"):
            if edits:
                plan = dict(card.get("plan") or {})
                plan.update(_safe_json(dict(edits)))
                card["plan"] = plan
                if self.plan is not None:
                    self.plan.update(plan)
            new_version = int(card.get("version") or 1) + 1
            self._update_card(card_id, version=new_version, plan=card.get("plan"))
            return {"ok": True, "version": new_version, "plan": card.get("plan")}
        held = self._held_call
        if held is None or held.get("card_id") != card_id:
            return failure("not_found", message="当前没有等待批准的计划。")
        if normalized == "exit":
            self.plan_pending = False
            self.builtin = None
            if self.task is not None:
                self.task.builtin = None
            self._update_card(card_id, status="done", resolved=time.time())
            self.stop()
            self._notice("已退出计划模式。", "plan_exit")
            return {"ok": True, "decision": "exit"}
        if normalized == "goal":
            self.set_builtin("goal")
            self.task.builtin = "goal"
            self.task.goal = str((card.get("plan") or {}).get("goal") or self.task.goal)
        if normalized in ("approve", "accept", "execute", "confirm", "run", "goal"):
            self.plan_pending = False
            receipt = {"ok": True, "approved": True, "plan": card.get("plan"),
                       "version": int(card.get("version") or 1), "message": "用户已批准计划。"}
            self._update_card(card_id, status="approved", resolved=time.time())
            self._set_state("running")
            self._finish_call(held["call_id"], held["name"], held["args"], receipt)
            return receipt
        if normalized in ("reject", "decline", "cancel"):
            self.plan_pending = False
            receipt = failure("plan_declined", message="用户未批准计划。", executed=False)
            self._update_card(card_id, status="rejected", resolved=time.time())
            self._set_state("running")
            self._finish_call(held["call_id"], held["name"], held["args"], receipt)
            return receipt
        return failure("invalid_arguments", field="action", message="未知计划动作。")

    # ------------------------------------------------------------------ 插件卡 / Skill 卡
    def _restore_project_cards(self, session: Session) -> None:
        # 历史工程可以重新打开。授权、提问等交互仍须由本轮任务重新发出。
        for entry in session.entries:
            if entry.get("kind") != "plugin":
                continue
            key = entry.get("card_id")
            pid = entry.get("project_id")
            if not isinstance(key, str) or not isinstance(pid, str) or not PLUGIN_ID_PATTERN.fullmatch(pid):
                continue
            if key not in self.cards:
                self._card_order.append(key)
            self.cards[key] = dict(entry)
        if not self.cards:
            return
        versions = self.runtime.installed_project_versions(card["project_id"] for card in self.cards.values())
        for card in self.cards.values():
            pid = card["project_id"]
            card["installed_version"] = versions.get(pid, "")
            card["trial_loaded"] = self.runtime.auth.gate_for(pid).loaded
            card["project"] = self.runtime.projects.summary(pid)
            if card["project"].get("missing"):
                card["status"] = "missing"
                card["actions"] = []

    @staticmethod
    def _plugin_install_info(card: Mapping[str, Any]) -> Dict[str, Any]:
        project = card.get("project") if isinstance(card.get("project"), Mapping) else {}
        complete = bool(project.get("complete"))
        installed = str(card.get("installed_version") or "").strip()
        version = str(project.get("version") or card.get("version") or "").strip()
        digest = str(project.get("digest") or "").strip()
        installed_digest = str(card.get("installed_digest") or "").strip()
        changed = installed != version or bool(installed_digest and installed_digest != digest)
        can_install = bool(complete and not installed)
        can_update = bool(complete and installed and changed)
        return {
            "complete": complete,
            "installed_version": installed,
            "version": version,
            "digest": digest,
            "can_install": can_install,
            "can_update": can_update,
            "trial_loaded": bool(card.get("trial_loaded")),
        }

    def pending_install_card(self) -> Optional[Dict[str, Any]]:
        """返回最适合展示在输入框上方常驻操作条的插件卡（没有则返回 None）。"""
        preferred_requested: Optional[Dict[str, Any]] = None
        preferred_trial: Optional[Dict[str, Any]] = None
        preferred_any: Optional[Dict[str, Any]] = None
        for card_id in reversed(self._card_order):
            card = self.cards.get(card_id)
            if not card or card.get("kind") != "plugin":
                continue
            info = self._plugin_install_info(card)
            if not (info["can_install"] or info["can_update"]):
                continue
            if card.get("install_dismissed") and str(card.get("dismissed_digest") or "") == info["digest"]:
                continue
            if card.get("install_requested") and preferred_requested is None:
                preferred_requested = card
            elif info["trial_loaded"] and preferred_trial is None:
                preferred_trial = card
            elif preferred_any is None:
                preferred_any = card
        return preferred_requested or preferred_trial or preferred_any

    def dismiss_plugin_install(self, card_id: str) -> Optional[Dict[str, Any]]:
        card = self.cards.get(card_id)
        if not card or card.get("kind") != "plugin":
            return None
        digest = self._plugin_install_info(card)["digest"]
        return self._update_card(
            card_id,
            install_dismissed=True,
            install_requested=False,
            dismissed_digest=digest,
        )

    def _handle_request_install_project(self, call_id: str, name: str, args: Mapping[str, Any]) -> None:
        project_id = str((args or {}).get("project_id") or "").strip()
        reason = str((args or {}).get("reason") or "").strip()
        if not project_id:
            self._finish_call(call_id, name, args, failure("invalid_arguments", field="project_id"))
            return
        try:
            summary = self.runtime.projects.summary(project_id)
        except Exception as exc:  # noqa: BLE001
            self._finish_call(
                call_id, name, args,
                failure("not_found", message=f"找不到插件工程「{project_id}」：{exc}"),
            )
            return
        if not isinstance(summary, Mapping) or not summary.get("complete"):
            self._finish_call(
                call_id, name, args,
                failure("incomplete_project", message="工程尚未包含完整清单或入口，请先补齐后再请求安装。"),
            )
            return
        versions = self.runtime.installed_project_versions([project_id])
        installed_version = str(versions.get(project_id, "") or "").strip()
        trial_loaded = bool(self.runtime.auth.gate_for(project_id).loaded)
        existing = next(
            (card for card in self.cards.values()
             if card.get("kind") == "plugin" and card.get("project_id") == project_id),
            None,
        )
        installed_digest = str((existing or {}).get("installed_digest") or "")
        version = str(summary.get("version") or "").strip()
        digest = str(summary.get("digest") or "").strip()
        selftest_status = "not_run"
        selftest_warning = ""
        report = getattr(self.runtime.projects, "reports", {}).get(project_id)
        if report is not None:
            report_digest = str(getattr(report, "content_sha256", "") or "").strip()
            details = dict(getattr(report, "details", {}) or {})
            if digest and report_digest and report_digest != digest:
                selftest_status = "stale"
                selftest_warning = "工程内容在最近一次自测后已修改，建议重新运行自测后再安装。"
            elif not getattr(report, "static_check_passed", True) or (
                details.get("numeric_state") == "failed"
                or details.get("interaction_state") == "failed"
                or details.get("smoke_state") == "failed"
            ):
                reason_text = (
                    str(details.get("static_error") or "")
                    or str(details.get("smoke_error") or "")
                    or str(details.get("interaction_error") or "")
                    or str(details.get("numeric_error") or "")
                    or "自测未通过"
                )
                self._finish_call(
                    call_id, name, args,
                    failure("selftest_failed", message=f"插件工程当前版本的离屏自测/冒烟未通过，已拦截安装请求：{reason_text}"),
                )
                return
            elif getattr(report, "passed", False) or details.get("smoke_state") == "passed":
                selftest_status = "passed"
            else:
                selftest_status = "not_run"
                selftest_warning = "尚未完成当前版本的离屏自测/冒烟测试，建议先自测确认不会影响主程序启动。"
        else:
            selftest_warning = "尚未完成当前版本的离屏自测/冒烟测试，建议先自测确认不会影响主程序启动。"
        changed = installed_version != version or bool(installed_digest and installed_digest != digest)
        if installed_version and not changed:
            self._finish_call(
                call_id, name, args,
                {
                    "ok": True,
                    "project_id": project_id,
                    "installed": True,
                    "already_installed": True,
                    "installed_version": installed_version,
                    "trial_loaded": trial_loaded,
                    "selftest_status": selftest_status,
                    "message": f"插件「{project_id}」v{installed_version} 已安装且内容未变更，无需重复安装。",
                },
            )
            return
        payload = {
            "project_id": project_id,
            "project": dict(summary),
            "trial_loaded": trial_loaded,
            "installed_version": installed_version,
            "install_requested": True,
            "install_dismissed": False,
            "dismissed_digest": "",
            "install_reason": reason,
            "selftest_status": selftest_status,
            "selftest_warning": selftest_warning,
            "last_action": name,
            "status": "open",
        }
        if existing:
            card = self._update_card(existing["card_id"], reanchor=True, **payload)
        else:
            card = self._record_card({"kind": "plugin", "card_id": _card_id("plugin"), **payload}, reanchor=True)
        self._pause_after_batch = True
        action_label = "更新安装" if installed_version else "安装"
        message = f"已在对话最底部与输入框上方显示「{action_label}」按钮，等待用户点击确认。"
        if selftest_warning:
            message += f" 注意：{selftest_warning}"
        receipt = {
            "ok": True,
            "project_id": project_id,
            "card_id": card["card_id"] if card else "",
            "installed": False,
            "awaiting_user_click": True,
            "installed_version": installed_version,
            "trial_loaded": trial_loaded,
            "selftest_status": selftest_status,
            "selftest_warning": selftest_warning,
            "message": message,
        }
        self._finish_call(call_id, name, args, receipt)

    def record_project_result(self, card_id: str, *, installed_version: str = "") -> None:
        """界面完成安装或结束试用后更新卡片，不暴露安装工具。"""
        card = self.cards.get(card_id)
        if not card or card.get("kind") != "plugin":
            return
        pid = card["project_id"]
        state = {"trial_loaded": self.runtime.auth.gate_for(pid).loaded}
        if installed_version:
            state["installed_version"] = installed_version
            state["installed_digest"] = (card.get("project") or {}).get("digest")
            state["install_requested"] = False
            state["install_dismissed"] = False
            state["dismissed_digest"] = ""
        self._update_card(card_id, **state)

    def _maybe_plugin_card(self, name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if name not in ("write_project_file", "delete_project_file", "check_project",
                        "test_project", "test_plugin_interaction", "load_project",
                        "reload_project", "rollback_project", "diff_project"):
            return
        project_id = str((args or {}).get("project_id") or "").strip()
        if not project_id or not result.get("ok"):
            return
        summary = self.runtime.projects.summary(project_id)
        existing = next((card for card in self.cards.values()
                         if card.get("kind") == "plugin" and card.get("project_id") == project_id), None)
        data = {
            "kind": "plugin",
            "card_id": existing["card_id"] if existing else _card_id("plugin"),
            "project_id": project_id,
            "project": summary,
            "trial_loaded": self.runtime.auth.gate_for(project_id).loaded,
            "last_action": name,
            "last_receipt": {key: result.get(key) for key in ("ok", "code", "message", "passed", "content_sha256", "digest") if key in result},
            "status": "open" if result.get("ok") else "error",
        }
        if existing:
            self._update_card(existing["card_id"], **{k: v for k, v in data.items() if k != "card_id"})
        else:
            versions = self.runtime.installed_project_versions([project_id])
            data["installed_version"] = versions.get(project_id, "")
            self._record_card(data)

    def plugin_action(self, card_id: str, action: str) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "plugin":
            return failure("not_found", message="插件卡不存在。")
        project_id = str(card.get("project_id") or "")
        normalized = str(action or "").strip().lower()
        mapping = {
            "test": "test_project",
            "check": "check_project",
            "diff": "diff_project",
            "load": "load_project",
            "reload": "reload_project",
            "rollback": "rollback_project",
        }
        tool_name = mapping.get(normalized)
        if tool_name is None:
            return failure(
                "not_authorized",
                message="安装、导出等边界动作只能由用户在界面上显式操作，模型/卡片不提供该入口。",
                requires_ui_confirm=True,
            )
        args: Dict[str, Any] = {"project_id": project_id}
        if tool_name in ("load_project", "reload_project"):
            digest = str((card.get("project") or {}).get("digest") or (card.get("project") or {}).get("content_sha256") or "")
            if digest:
                args["confirmed_content_sha256"] = digest
        result = dict(self._execute_tool(tool_name, args))
        self._record_entry(tool_entry(tool_name, args, result, summary=self._tool_summary(tool_name, result),
                                      time=time.time(), turn=self._turn_index))
        self._maybe_plugin_card(tool_name, args, result)
        return result

    def skill_action(self, card_id: str, action: str, **edits: Any) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if card is None or card.get("kind") != "skill":
            return failure("not_found", message="Skill 预览卡不存在。")
        normalized = str(action or "").strip().lower()
        if normalized == "cancel":
            self._update_card(card_id, status="cancelled", resolved=time.time())
            return {"ok": True, "cancelled": True}
        store = self.skill_store
        if store is None:
            try:
                store = SkillStore()
            except Exception:
                return failure("input_unavailable", message="Skill 存储不可用。")
        name = str(edits.get("name") or card.get("name") or "").strip()
        summary = str(edits.get("summary") or card.get("summary") or "").strip()
        body = str(edits.get("body") or card.get("body") or "").strip()
        try:
            if normalized == "replace":
                skill_id = str(edits.get("skill_id") or card.get("skill_id") or "").strip()
                if not skill_id:
                    return failure("invalid_arguments", field="skill_id", message="替换需要指定 Skill。")
                saved = store.save(name, summary, body, skill_id=skill_id, replace=True)
            else:
                saved = store.save(name, summary, body)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", "") == "name_conflict":
                conflict = exc.details.get("existing") or {}
                self._update_card(card_id, conflict=conflict, skill_id=conflict.get("id"))
                return {"ok": True, "saved": False, "conflict": conflict}
            return failure("action_failed", message=str(getattr(exc, "message", exc))[:300])
        self._update_card(card_id, status="saved", name=name, summary=summary, body=body,
                          skill_id=saved.id, resolved=time.time())
        return {"ok": True, "saved": True, "skill_id": saved.id}

    # ------------------------------------------------------------------ 排队补充
    def _start_queued_turn(self) -> None:
        if self._closed or self._restorable_pending or self.paused:
            return
        if self.state != "idle":
            return
        if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
            return
        while self._queued_appends:
            item = self._queued_appends.pop(0)
            text = str((item or {}).get("text") if isinstance(item, Mapping) else item or "").strip()
            if not text:
                continue
            if isinstance(item, Mapping):
                entry_id = str(item.get("entry_id") or "")
                if entry_id:
                    for entry in self.session.entries:
                        if isinstance(entry, dict) and str(entry.get("id") or "") == entry_id:
                            entry.pop("pending", None)
                    self._save_session()
            result = self.send(text)
            if result.get("ok"):
                return
            break

    # ------------------------------------------------------------------ 多段恢复
    def _verify_restore(self, task: TaskRecord) -> Tuple[List[str], str]:
        diffs: List[str] = []
        seen: set = set()

        def add(text: str) -> None:
            if text and text not in seen:
                seen.add(text)
                diffs.append(text)

        session = self.session
        workspace = getattr(self.runtime, "workspace", None)
        expected: Dict[Tuple[str, str], Dict[str, Any]] = {}
        targets: set = set()
        exports: List[str] = []
        for entry in session.entries:
            if not isinstance(entry, Mapping) or entry.get("kind") != "tool":
                continue
            if entry.get("origin", "agent") != "agent":
                continue
            result = entry.get("result")
            args = entry.get("args")
            if not isinstance(result, Mapping) or not isinstance(args, Mapping):
                continue
            if result.get("ok") is False:
                continue
            sid = str(args.get("source_id") or result.get("source_id") or "")
            pid = str(args.get("page_id") or result.get("page_id") or "")
            if entry.get("name") == "describe_page" and sid and pid:
                expected[(sid, pid)] = dict(result)
            if sid and pid:
                targets.add((sid, pid))
            rid = str(result.get("result_page_id") or "")
            if rid and sid:
                targets.add((sid, rid))
            if entry.get("name") in ("export_1d", "export_map") and isinstance(result.get("filename"), str):
                exports.append(str(result.get("filename")))
        file_items: List[Dict[str, Any]] = []
        for ev in task.evidence or ():
            if isinstance(ev, Mapping) and ev.get("kind") == "file" and isinstance(ev.get("ref"), str):
                file_items.append(dict(ev))
        if not file_items and exports:
            for filename in dict.fromkeys(exports):
                file_items.append({"ref": filename, "digest": ""})
        source_ids: set = set()
        if workspace is not None:
            try:
                source_ids = {str(getattr(item, "source_id", "")) for item in (workspace.list_sources() or ())}
            except Exception:
                source_ids = set()
        for sid in sorted({sid for sid, _pid in targets}):
            if source_ids and sid not in source_ids:
                add("数据源不存在或已关闭：" + sid[:8])
        for (sid, pid), result in list(expected.items()):
            if source_ids and sid not in source_ids:
                continue
            page = workspace.get_page(pid) if workspace is not None else None
            if page is None:
                add("页面不存在：" + pid[:12])
                continue
            previous = getattr(self.runtime, "_suppress_tool_record", False)
            self.runtime._suppress_tool_record = True
            try:
                current = self.runtime.execute_tool("describe_page", {"page_id": pid},
                                                    session_id=self.session_id)
            except Exception:
                current = {"ok": False, "error_code": "operation_failed"}
            finally:
                self.runtime._suppress_tool_record = previous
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
            if (sid, pid) in expected or (source_ids and sid not in source_ids):
                continue
            page = workspace.get_page(pid) if workspace is not None else None
            if page is None:
                add("页面不存在：" + pid[:12])
        directory = self._export_directory()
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
                    if expected_digest and _sha256_file(path) != expected_digest:
                        add("导出文件内容已变化：" + name)
                except OSError:
                    add("导出文件无法读取：" + name)
        project_id = str(getattr(session, "project_id", "") or "")
        if project_id:
            summary: Dict[str, Any] = {}
            try:
                summary = self.runtime.projects.summary(project_id)
            except Exception:
                summary = {}
            if not (summary.get("digest") or summary.get("content_sha256") or summary.get("content_digest")
                    or summary.get("version") or summary.get("exists")):
                exists = False
                try:
                    exists = bool(self.runtime.projects.exists(project_id))
                except Exception:
                    exists = False
                if not exists:
                    add("绑定工程不存在：" + project_id)
            else:
                usage = task.usage if isinstance(task.usage, Mapping) else {}
                stored_digest = str(usage.get("project_digest") or "")
                stored_version = str(usage.get("project_version") or "")
                digest = str(summary.get("digest") or summary.get("content_sha256")
                             or summary.get("content_digest") or "")
                current_version = str(summary.get("version") or "")
                if stored_digest and digest and stored_digest != digest:
                    add("工程内容已变化：" + project_id)
                elif stored_version and current_version and stored_version != current_version:
                    add("工程版本已变化：" + project_id)
        summary_text = "已核对页面 %d 个、文件 %d 个" % (len(expected), len(file_items))
        if project_id:
            summary_text += "、工程 " + project_id
        return diffs, summary_text

    def _resolve_restore_cards(self, status: str = "resolved") -> None:
        for card_id, rec in list(self._restore_choice_cards.items()):
            if not isinstance(rec, dict):
                continue
            if rec.get("status") == "open":
                card = dict(rec.get("card") or {})
                card["status"] = status
                rec["card"] = card
                rec["status"] = status
                if card_id in self.cards:
                    self._update_card(card_id, status=status, resolved=time.time())
        self._restore_choice_cards = {}

    def _reset_runtime_only_keep_task(self) -> None:
        self._abandon_deferred("reset")
        self._task_token += 1
        self._deferred = None
        self._conflict_hold = None
        self._conflict_wait = None
        self._pending_batch = []
        self._held_call = None
        self._current_call = None
        self._turn = None
        self._user_text = ""
        self._goal_card_id = ""
        self.cards = {}
        self._card_order = []
        self._question_supplement = {}
        self._pending_intent_directives = []
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._view_confirm = None
        self._view_switch_consented = False
        self._restore_differences = []
        self._queued_appends = []
        self.paused = False
        self.state = "idle"
        self._stream_text = ""
        self._stream_reasoning = ""

    def restore_continue(self, instruction: str = "") -> _BoolDict:
        if self._closed:
            return _BoolDict(ok=False, error_code="stale_instance")
        self._ambiguous_pending = None
        if not self._restorable_pending:
            if self.task is not None and self.task.state == PAUSED:
                self.resume()
                return _BoolDict(ok=True, resumed=True, state=self.state)
            return _BoolDict(ok=False, error_code="not_restorable")
        task = self.task
        if task is None:
            return _BoolDict(ok=False, error_code="not_restorable")
        self._reset_runtime_only_keep_task()
        task = self.task
        session = self.session
        self.oneshot = bool((task.usage or {}).get("oneshot")) if isinstance(task.usage, Mapping) else False
        if task.work_mode in ("analysis", "authoring"):
            session.work_mode = task.work_mode
        self.builtin = task.builtin if task.builtin in ("plan", "goal") else None
        self.skills = [str(item) for item in (task.skills or ()) if str(item).strip()][:32]
        recovered, unresolved = self._recover_intents()
        if recovered:
            self._notice("已核对并复用中断前写入的结果：" + "；".join(recovered[:4]), "intent_recovered")
        diffs, summary = self._verify_restore(task)
        for item in unresolved:
            label = "写入结果待核对：" + item
            if label not in diffs:
                diffs.append(label)
        if diffs:
            self._restore_differences = list(diffs)
            self._restorable_pending = True
            task.state = PAUSED
            task.reason = "继续任务前需要核对差异"
            session.task = task.to_dict()
            card_id = "restore-" + task.id[:10]
            existing = self._restore_choice_cards.get(card_id)
            if existing and existing.get("status") == "open":
                card = existing["card"]
            else:
                card = {
                    "kind": "choice", "card_id": card_id, "status": "open",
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
                    "verify_summary": summary,
                }
                card = self._record_card(card)
                self._restore_choice_cards[card_id] = {
                    "card_id": card_id, "card": dict(card), "status": "open",
                }
            self._notice("核对发现差异：" + "；".join(diffs[:8]), "restore_diff")
            self._save_session()
            return _BoolDict(ok=True, status="diff", diffs=list(diffs), card_id=card_id,
                             state=self.state)
        return self._start_restored_task([], redo=False, instruction=instruction)

    def _start_restored_task(self, differences: Sequence[str], redo: bool = False,
                             instruction: str = "") -> _BoolDict:
        task = self.task
        if task is None:
            return _BoolDict(ok=False, error_code="not_restorable")
        self._restorable_pending = False
        self._resolve_restore_cards("resolved")
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._pending_intent_directives = []
        self._held_call = None
        self._current_call = None
        self._pending_batch = []
        self._turn = None
        self.paused = False
        self.state = "idle"
        session = self.session
        if task.work_mode in ("analysis", "authoring"):
            session.work_mode = task.work_mode
        self.builtin = task.builtin if task.builtin in ("plan", "goal") else None
        self.skills = [str(item) for item in (task.skills or ()) if str(item).strip()][:32]
        self.oneshot = bool((task.usage or {}).get("oneshot")) if isinstance(task.usage, Mapping) else False
        if isinstance(task.pending, list):
            task.pending = [item for item in task.pending
                            if not (isinstance(item, Mapping) and item.get("kind") == "intent")]
        if task.state in _FINAL_TASK_STATES:
            return _BoolDict(ok=False, error_code="task_finished")
        try:
            transition(task, TASK_RUNNING, "继续未完成的任务")
        except Exception:
            task.state = TASK_RUNNING
        session.task = task.to_dict()
        if self.builtin == "goal":
            self._goal_card_id = "goal-" + task.id[:10]
        prompt = ("继续上次未完成的任务。目标：" + str(task.goal or "")
                  + "。宿主已重新取得数据源与目录授权，并核对了版本、选区及帧、已写文件和工程摘要。")
        if differences:
            prompt += ("核对差异：" + "；".join(str(item) for item in list(differences)[:10])
                       + "。只重做缺失或变化的部分，保留并复用仍然有效的结果，不要重复已完成的步骤。")
        else:
            prompt += "核对未发现差异，请从断点继续，不要重复已完成的步骤。"
        prompt += " 重启不会复用临时数组、图片引用、旧授权和未决批准；旧批准只作为历史记录。"
        if instruction:
            prompt += " 用户补充：" + str(instruction)
        self._notice("已重新核对授权与版本，继续未完成任务。", "restore_continue")
        self._save_session()
        try:
            settings = self.config.settings()
        except Rejected as exc:
            self._handle_error(exc)
            return _BoolDict(ok=False, error_code=str(exc.code))
        try:
            self._begin_turn(prompt, settings, resume=True)
        except Rejected as exc:
            self._handle_error(exc)
            return _BoolDict(ok=False, error_code=str(exc.code))
        return _BoolDict(ok=True, status="continuing", state=self.state,
                         differences=list(differences))

    def restore_end(self) -> _BoolDict:
        if self._closed:
            return _BoolDict(ok=False, error_code="stale_instance")
        task = self.task
        if task is None:
            self._restorable_pending = False
            return _BoolDict(ok=True, ended=False, state=self.state)
        self._resolve_restore_cards("resolved")
        self._restore_differences = []
        self._restorable_pending = False
        self._ambiguous_pending = None
        self._cancelled_steps = []
        self._blank_view_requested = False
        self._blank_view_consented = False
        self._view_confirm = None
        self._pending_intent_directives = []
        self._queued_appends = []
        if task.state not in _FINAL_TASK_STATES:
            try:
                transition(task, STOPPED, "用户结束未完成任务")
            except Exception:
                task.state = STOPPED
        self.builtin = None
        self.session.task = task.to_dict()
        self._notice("已结束上次未完成的任务，已有产物会保留。", "restore_end")
        if any(isinstance(card, Mapping) and card.get("kind") == "goal" for card in self.cards.values()):
            self._update_goal_card("stopped", [item for item in task.criteria if isinstance(item, Criterion)],
                                   str(task.reason or ""))
        self._save_session()
        return _BoolDict(ok=True, ended=True, state=self.state)

    # ------------------------------------------------------------------ 冲突卡交互
    def _open_conflict_card(self, call_id: str, name: str, args: Mapping[str, Any],
                            result: Mapping[str, Any]) -> None:
        if self.task is None or self.task.state in _FINAL_TASK_STATES:
            self._finish_call(call_id, name, args, result)
            return
        action = str(result.get("conflict_action") or result.get("action") or "ask")
        reason = str(result.get("conflict_reason") or result.get("reason") or "")
        message = str(result.get("message") or "这一步与其他会话有冲突，需要你确认。")
        card_id = _card_id("conflict")
        if action == "pause_ask":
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
        card = {
            "kind": "choice", "card_id": card_id, "status": "open", "prompt": message,
            "context": context, "options": options, "allow_text": False,
            "family": "conflict", "conflict_action": action,
        }
        recorded = self._record_card(card)
        self._conflict_hold = {
            "card_id": card_id, "card": dict(recorded), "call_id": call_id, "name": name,
            "args": dict(args or {}), "action": action, "reason": reason, "message": message,
            "status": "open",
        }
        self._held_call = {"call_id": call_id, "name": name, "args": dict(args or {}), "card_id": card_id}
        self._set_state("waiting_question")

    def _conflict_option_from_text(self, text: Any, action: Any) -> str:
        compact = str(text or "").strip().replace(" ", "").replace("　", "")
        if not compact:
            return ""
        if str(action or "ask") == "pause_ask":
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

    def resolve_conflict(self, card_id: str, option: Any, *, text: str = "") -> _BoolDict:
        rec = self._conflict_hold
        if not isinstance(rec, dict) or rec.get("status") == "resolved":
            if rec is None:
                return _BoolDict(ok=False, error_code="not_found")
        if not isinstance(rec, dict) or str(rec.get("card_id") or "") != str(card_id):
            rec = self._conflict_hold if isinstance(self._conflict_hold, dict) and self._conflict_hold.get("card_id") == card_id else None
        if not isinstance(rec, dict):
            return _BoolDict(ok=False, error_code="not_found", message="冲突卡不存在或已处理。")
        action = str(rec.get("action") or "ask")
        raw = str(option or "").strip()
        wait_aliases = {"wait", "等待", "等待另一个会话完成", "等对方完成", "等对方", "稍后"}
        apply_aliases = {"apply", "仍然应用", "继续", "继续应用", "还是应用", "仍然继续", "同意"}
        skip_aliases = {"skip", "跳过", "跳过这一步"}
        decline_aliases = {"decline", "不执行", "拒绝", "取消"}
        if action == "pause_ask":
            if raw in wait_aliases:
                choice = "wait"
            elif raw in apply_aliases:
                choice = "apply"
            elif raw in skip_aliases or raw in decline_aliases:
                choice = "skip"
            else:
                choice = self._conflict_option_from_text(raw or text, action)
        else:
            if raw in apply_aliases:
                choice = "apply"
            elif raw in decline_aliases or raw in skip_aliases:
                choice = "decline"
            else:
                choice = self._conflict_option_from_text(raw or text, action)
        if choice not in ("wait", "apply", "skip", "decline"):
            self._notice("请选择一个有效选项。", "invalid_answer")
            return _BoolDict(ok=False, error_code="invalid_arguments", message="请选择一个有效选项。")
        self._update_card(card_id, status="resolved", choice={"option": choice, "text": str(text or "")[:200]})
        rec["status"] = "resolved"
        self._conflict_hold = None
        self._held_call = None
        call = {"call_id": rec.get("call_id"), "name": rec.get("name"), "args": dict(rec.get("args") or {})}
        if choice == "wait":
            self._conflict_wait = {"call": call, "card_id": card_id, "created": time.time()}
            try:
                if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
                    transition(self.task, WAITING_BACKGROUND, "等待另一个会话完成")
                    self.session.task = self.task.to_dict()
            except Exception:
                pass
            self._set_state("waiting_background")
            self._save_session()
            return _BoolDict(ok=True, choice="wait", state=self.state)
        if choice == "apply":
            self._set_state("running")
            if call.get("name"):
                result = self._execute_tool(call["name"], call["args"], override_conflict=True)
                self._process_tool_result(str(call.get("call_id") or ""), str(call.get("name") or ""),
                                          call["args"], result)
            return _BoolDict(ok=True, choice="apply", state=self.state)
        if choice == "skip":
            receipt = failure("skipped", executed=False,
                              message="已跳过这一步，其他步骤继续。",
                              next_step="已跳过这一步。",
                              next_action="这一步已跳过；请继续剩余步骤，不要重复这一步。")
        else:
            receipt = failure("declined", executed=False,
                              message=str(rec.get("message") or "已拒绝这一步，不会执行。"),
                              next_action="用户拒绝执行这一步；不要覆盖、替换或重复该操作，请说明并继续可做的部分。")
        self._set_state("running")
        self._finish_call(str(call.get("call_id") or ""), str(call.get("name") or ""),
                          call["args"], receipt)
        return _BoolDict(ok=True, choice=choice, state=self.state)

    def _pump_conflict_wait(self) -> None:
        rec = self._conflict_wait
        if not isinstance(rec, dict):
            return
        if self._closed:
            self._conflict_wait = None
            return
        call = rec.get("call") or {}
        name = str(call.get("name") or "")
        args = dict(call.get("args") or {})
        conflict = None
        try:
            checker = getattr(self.runtime, "conflict_block", None)
            if callable(checker):
                conflict = checker(self.session_id, name, args)
        except Exception:
            conflict = None
        if conflict is not None:
            return
        self._conflict_wait = None
        if self.state == "waiting_background":
            try:
                self._set_state("running")
            except Exception:
                self.state = "running"
        result = self._execute_tool(name, args)
        self._process_tool_result(str(call.get("call_id") or ""), name, args, result)

    # ------------------------------------------------------------------ 后台阶段 (deferred)
    def _begin_deferred_call(self, call_id: str, name: str, args: Mapping[str, Any]) -> bool:
        jobs = getattr(self.runtime, "jobs", None)
        if jobs is None:
            return False
        timeout = float(_DEFERRED_TIMEOUTS.get(name, 60.0) or 60.0)
        session_id = self.session_id
        task_id = str(self.task.id) if self.task is not None else session_id
        snapshot_args = dict(args or {})
        options = {}
        if name == "measure" and hasattr(self.runtime, "prepare_measurement"):
            try:
                captured = self.runtime.prepare_measurement(session_id, snapshot_args)
                if captured is None:
                    return False
                options["measurement_snapshot"] = captured
            except Rejected as exc:
                self._process_tool_result(call_id, name, args, exc.receipt())
                return True
            except Exception:
                self._process_tool_result(call_id, name, args, failure("input_unavailable", executed=False))
                return True

        def _job(token: Any, progress: Any) -> Dict[str, Any]:
            try:
                progress(0.05, "开始 " + str(name))
            except Exception:
                pass
            previous = getattr(self.runtime, "_suppress_tool_record", False)
            self.runtime._suppress_tool_record = True
            try:
                outcome = self.runtime.execute_tool(name, snapshot_args, session_id=session_id, **options)
            except Rejected as exc:
                outcome = exc.receipt()
            except Exception as exc:  # noqa: BLE001
                outcome = failure("action_failed", message=str(exc)[:300], executed=False)
            finally:
                self.runtime._suppress_tool_record = previous
            try:
                progress(1.0, "完成 " + str(name))
            except Exception:
                pass
            return dict(outcome) if isinstance(outcome, Mapping) else {}

        try:
            handle = jobs.submit(
                _job, kind="agent-" + name, heavy=True, timeout=timeout,
                session_id=session_id, task_id=task_id, batch_id=str(self._turn_index),
            )
        except Exception:
            return False
        self._deferred = {
            "call_id": call_id, "name": name, "args": snapshot_args,
            "handle": handle, "job_id": handle.id, "started": time.time(),
        }
        if self.task is not None:
            if not isinstance(self.task.background, dict):
                self.task.background = {}
            self.task.background[handle.id] = {
                "task_id": handle.id, "state": "queued", "progress": 0.0,
                "note": "", "phase": "run", "tool": name,
                "status": {"task_id": handle.id, "state": "queued", "progress": 0.0, "note": ""},
            }
            try:
                transition(self.task, WAITING_BACKGROUND, "等待后台计算")
            except Exception:
                pass
            self.session.task = self.task.to_dict()
        self._save_session()
        self._set_state("waiting_background")
        self._emit("background", {"job_id": handle.id, "state": "queued", "tool": name})
        return True

    def _pump_deferred(self) -> None:
        rec = self._deferred
        if not isinstance(rec, dict):
            return
        handle = rec.get("handle")
        jobs = getattr(self.runtime, "jobs", None)
        if handle is None or jobs is None:
            self._deferred = None
            return
        try:
            jobs.reap()
            jobs.drain()
        except Exception:
            pass
        state = str(getattr(handle, "state", "") or "")
        progress = float(getattr(handle, "progress", 0.0) or 0.0)
        note = str(getattr(handle, "message", "") or "")
        if self.task is not None and isinstance(self.task.background, dict):
            entry = self.task.background.get(handle.id)
            if isinstance(entry, dict):
                changed = (entry.get("state") != state or entry.get("progress") != progress
                           or entry.get("note") != note)
                entry["state"] = state
                entry["progress"] = progress
                entry["note"] = note
                status = entry.get("status")
                if isinstance(status, dict):
                    status["state"] = state
                    status["progress"] = progress
                    status["note"] = note
                if changed:
                    self._emit("background", {"job_id": handle.id, "state": state,
                                              "progress": progress, "note": note,
                                              "tool": rec.get("name")})
        if not handle.done():
            return
        self._deferred = None
        if state == "succeeded":
            raw = handle.result
            result = dict(raw) if isinstance(raw, Mapping) else failure("operation_failed")
        elif state == "timed_out":
            result = failure("timeout", message="后台计算超时。", executed=False)
        elif state == "cancelled":
            result = failure("cancelled", message="后台计算已取消。", executed=False)
        else:
            result = failure(str(getattr(handle, "error_code", "") or "operation_failed"),
                             message=str(getattr(handle, "error_message", "") or ""),
                             executed=False)
        if self.task is not None and self.task.state == WAITING_BACKGROUND:
            try:
                transition(self.task, TASK_RUNNING, "后台计算结束")
            except Exception:
                pass
        if self.task is not None:
            if isinstance(self.task.background, dict) and handle.id in self.task.background:
                self.task.background[handle.id]["state"] = state
            self.session.task = self.task.to_dict()
        self._save_session()
        if self.state == "waiting_background":
            try:
                self._set_state("running")
            except Exception:
                self.state = "running"
        self._process_tool_result(str(rec.get("call_id") or ""), str(rec.get("name") or ""),
                                  rec.get("args") or {}, result)

    def _cancel_deferred(self, reason: str = "cancelled") -> Optional[Dict[str, Any]]:
        rec = self._deferred
        if not isinstance(rec, dict):
            return None
        self._deferred = None
        handle = rec.get("handle")
        jobs = getattr(self.runtime, "jobs", None)
        if handle is not None and jobs is not None:
            try:
                jobs.cancel(handle.id)
            except Exception:
                pass
        if self.task is not None and isinstance(self.task.background, dict):
            job_id = rec.get("job_id")
            entry = self.task.background.get(job_id)
            if isinstance(entry, dict):
                entry["state"] = "cancelled"
                status = entry.get("status")
                if isinstance(status, dict):
                    status["state"] = "cancelled"
            if self.task.state == WAITING_BACKGROUND:
                try:
                    transition(self.task, TASK_RUNNING, "后台计算已取消")
                except Exception:
                    pass
            self.session.task = self.task.to_dict()
        return rec

    def _abandon_deferred(self, reason: str = "reset") -> bool:
        rec = self._deferred
        if not isinstance(rec, dict):
            return False
        self._deferred = None
        handle = rec.get("handle")
        jobs = getattr(self.runtime, "jobs", None)
        if handle is not None and jobs is not None:
            try:
                jobs.cancel(handle.id)
            except Exception:
                pass
        return True

    def toggle_source(self, source_id: str, on: bool) -> Dict[str, Any]:
        if self._closed:
            return failure("stale_instance")
        toggle = getattr(self.runtime, "toggle_source", None)
        if callable(toggle):
            sources = toggle(self.session_id, str(source_id or ""), bool(on))
        else:
            sources = []
        return {"ok": True, "sources": list(sources)}

    def set_directory(self, path: Any) -> Dict[str, Any]:
        if self._closed:
            return failure("stale_instance")
        setter = getattr(self.runtime, "set_export_directory", None)
        if callable(setter):
            result = setter(path)
        else:
            try:
                resolved = Path(str(path)).resolve(strict=True) if path else None
            except OSError:
                return failure("invalid_directory", message="导出目录不存在或无法访问。")
            if resolved is not None and not resolved.is_dir():
                return failure("invalid_directory", message="请选择一个存在的导出目录。")
            self.config.set_directory(str(resolved) if resolved else None)
            result = {"ok": True, "directory": str(resolved) if resolved else None}
        if not result.get("ok"):
            self._notice("导出目录不存在或无法访问。", "invalid_directory")
            return dict(result)
        self.config.directory = result.get("directory")
        return dict(result)

    def open_result(self, page_id: str) -> Dict[str, Any]:
        workspace = getattr(self.runtime, "workspace", None)
        if workspace is None or not page_id:
            return failure("not_found")
        try:
            receipt = workspace.activate_page(str(page_id))
            payload = dict(receipt.to_dict()) if hasattr(receipt, "to_dict") else dict(receipt or {})
        except Exception as exc:
            return failure("action_failed", message=str(exc)[:200])
        payload.setdefault("ok", True)
        return payload

    def choice_action(self, card_id: str, choice: Any) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        if not isinstance(card, Mapping) or card.get("kind") != "choice":
            return failure("not_found", message="选择卡不存在。")
        if card.get("status") != "open":
            return failure("not_found", message="选择卡已处理。")
        text = ""
        if isinstance(choice, Mapping):
            option = choice.get("option", choice.get("id", ""))
            text = str(choice.get("text") or "")
        else:
            option = choice
        normalized = str(option or "").strip()
        if card_id in self._restore_choice_cards:
            if normalized in ("end", "结束任务", "结束"):
                self._update_card(card_id, status="resolved", choice={"option": normalized, "text": text[:200]})
                return dict(self.restore_end())
            if normalized in ("redo_missing", "只重做缺失或变化的部分"):
                self._update_card(card_id, status="resolved", choice={"option": normalized, "text": text[:200]})
                self._restore_choice_cards.pop(card_id, None)
                return dict(self._start_restored_task(list(self._restore_differences), redo=True,
                                                      instruction=text))
            if normalized in ("rebind", "重新选择数据源或导出目录"):
                self._update_card(card_id, status="resolved", choice={"option": normalized, "text": text[:200]})
                self._restore_choice_cards.pop(card_id, None)
                task = self.task
                if task is None:
                    return failure("not_found")
                diffs, summary = self._verify_restore(task)
                if diffs:
                    self._restore_differences = list(diffs)
                    self._restorable_pending = True
                    task.state = PAUSED
                    task.reason = "继续任务前需要核对差异"
                    self.session.task = task.to_dict()
                    new_card = self._record_card({
                        "kind": "choice", "card_id": "restore-" + uuid.uuid4().hex[:8],
                        "status": "open", "prompt": "继续任务前需要核对差异",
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
                        "allow_text": True, "verify_summary": summary,
                    })
                    new_id = str(new_card.get("card_id"))
                    self._restore_choice_cards[new_id] = {
                        "card_id": new_id, "card": dict(new_card), "status": "open",
                    }
                    self._notice("重新核对仍有差异：" + "；".join(diffs[:8]), "restore_diff")
                    return {"ok": True, "status": "diff", "diffs": list(diffs), "card_id": new_id}
                return dict(self._start_restored_task([], redo=False, instruction=text))
            return failure("invalid_arguments", field="choice", message="未知恢复选项。")
        if isinstance(self._conflict_hold, dict) and str(self._conflict_hold.get("card_id")) == str(card_id):
            return dict(self.resolve_conflict(card_id, normalized, text=text))
        self._update_card(card_id, status="resolved", choice=_safe_json(choice))
        return {"ok": True, "card_id": card_id, "choice": _safe_json(choice)}

    # ------------------------------------------------------------------ 控制
    def pause(self) -> Dict[str, Any]:
        if self.state == "idle":
            return {"ok": True, "state": self.state}
        if self.state != "paused":
            self._paused_state = self.state
        self.paused = True
        if self._turn is not None:
            try:
                self._set_state("paused")
            except Exception:
                self.state = "paused"
            if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
                try:
                    self.session.task = self.task.to_dict()
                except Exception:
                    pass
            self._save_session()
        return {"ok": True, "state": self.state}

    def resume(self) -> Dict[str, Any]:
        if not self.paused:
            return {"ok": True, "state": self.state}
        self.paused = False
        target = str(getattr(self, "_paused_state", "") or "")
        if self.state == "paused":
            if target in ("", "paused", "idle"):
                target = "running" if self._turn is not None else "idle"
            try:
                self._set_state(target)
            except Exception:
                self.state = target
            if self.task is not None and self.task.state == PAUSED:
                try:
                    target_state = {
                        "waiting_question": WAITING_ANSWER,
                        "waiting_permission": WAITING_PERMISSION,
                        "waiting_plan": WAITING_PLAN,
                        "waiting_background": WAITING_BACKGROUND,
                    }.get(target, TASK_RUNNING)
                    transition(self.task, target_state, "继续任务")
                    self.session.task = self.task.to_dict()
                except Exception:
                    pass
        return {"ok": True, "state": self.state}

    def stop(self) -> Dict[str, Any]:
        if self.state == "idle" and self._turn is None:
            return {"ok": True, "state": "idle", "message": "当前没有运行中的回合。"}
        self._cancelled = True
        deferred = self._cancel_deferred("stopped")
        self._conflict_wait = None
        self._conflict_hold = None
        held, self._held_call = self._held_call, None
        self._pending_batch = []
        if held is not None and self._turn is not None:
            result = failure("cancelled", message="用户停止了当前任务。", executed=False)
            try:
                self._turn.settle(held["call_id"], held["name"], held["args"], result, session=_TurnAdapter(self))
            except Exception:
                pass
        if isinstance(deferred, dict):
            receipt = failure("cancelled", message="后台计算已取消。", executed=False)
            try:
                if self._turn is not None:
                    self._turn.settle(deferred.get("call_id"), deferred.get("name"),
                                      deferred.get("args") or {}, receipt, session=_TurnAdapter(self))
                self._record_entry(tool_entry(str(deferred.get("name") or ""),
                                              deferred.get("args") or {}, receipt,
                                              summary="已取消", time=time.time(),
                                              call_id=str(deferred.get("call_id") or ""),
                                              turn=self._turn_index))
            except Exception:
                pass
        for card_id in list(self.cards):
            card = self.cards.get(card_id)
            if card is not None and card.get("status") == "open":
                self._update_card(card_id, status="cancelled", resolved=time.time())
        self.plan_pending = False
        if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
            try:
                transition(self.task, STOPPED, "用户停止了当前任务")
                self.session.task = self.task.to_dict()
            except Exception:
                pass
        self._record_notice("已停止当前任务。", code="stopped")
        self._close_turn(assistant_text=None, state="idle")
        self._set_state("idle")
        return {"ok": True, "state": "idle"}

    def wait_idle(self, timeout: float = 5.0, poll: float = 0.005) -> str:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            self.tick()
            if self.state in ("idle", "error", "waiting_permission", "waiting_question", "waiting_plan"):
                return self.state
            time.sleep(poll)
        self.tick()
        return self.state

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancelled = True
        self._abandon_deferred("close")
        self._conflict_hold = None
        self._conflict_wait = None
        self._queued_appends = []
        for card_id in list(self.cards):
            card = self.cards.get(card_id)
            if card is not None and card.get("status") == "open":
                card["status"] = "cancelled"
        self._pending_batch = []
        self._held_call = None
        self._turn = None
        self._listeners.clear()


__all__ = ["ChatController"]
