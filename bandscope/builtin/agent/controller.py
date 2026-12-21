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

from bandscope.contracts.agent import AuthorizationClass
from bandscope.contracts.plugin import PLUGIN_ID_PATTERN

from . import card_flow
from . import goal_verification
from . import intent as intent_module
from . import operation_history
from . import operations
from . import prompts
from . import read_batch
from . import requirements
from . import task_completion
from . import tool_dispatch
from .deepseek import MAX_CONTEXT, MIN_CONTEXT, Turn, strip_tool_history
from .jobs import CancelToken
from .model_capabilities import CapabilityError, normalize_endpoint, resolve_capabilities
from .sessions import (
    PROJECT_TOOLS, Session, auto_title, clean_history, infer_session_project_id, jsonable, tool_entry,
)
from .skills import SkillStore
from .task_state import (
    BLOCKED,
    BLOCKED_CRITERION,
    DONE,
    PAUSED,
    PASSED,
    PENDING,
    PHASE_CONTINUING,
    PHASE_NONE,
    PHASE_RECOVERING,
    PREPARING,
    RUNNING as TASK_RUNNING,
    STOPPED,
    WAITING_ANSWER,
    WAITING_BACKGROUND,
    WAITING_PERMISSION,
    WAITING_PLAN,
    Criterion,
    TaskRecord,
    bump_scope_version,
    classify_attention,
    is_progress,
    set_phase,
    transition,
)
from .tools import TOOLS, Rejected, chat_toolset, failure, is_write, toolset

_READ_ONLY_DURING_PLAN = frozenset({
    "get_workspace", "describe_page", "observe_plot", "measure", "preview",
    "inspect_controls", "run_selection_edc", "list_page_types", "list_plugin_actions",
    "describe_plugin_action", "inspect_plugin_contracts", "query_plugin_api",
    "list_projects", "find_project", "search_project_files", "read_project_file", "diff_project", "check_project",
    "task_status", "task_stop", "ask_user", "present_plan", "update_goal",
})

_SUMMARY_LIMIT = 300
_FORBIDDEN_EVIDENCE = goal_verification.FORBIDDEN_EVIDENCE
_NO_RECORD_ERROR_CODES = goal_verification.NO_RECORD_ERROR_CODES
_FINAL_TASK_STATES = frozenset({DONE, STOPPED})
_DEFERRED_TOOLS = frozenset({
    "measure", "export_1d", "export_map", "search_project_files", "test_project", "test_plugin_interaction",
    "run_oneshot_code",  # Plugin commands can touch Qt and must stay on the UI thread.
})
_PROJECT_TOOLS = PROJECT_TOOLS
_DEFERRED_TIMEOUTS = {
    "measure": 180.0,
    "export_1d": 60.0,
    "export_map": 60.0,
    "search_project_files": 10.0,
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


_sha256_file = goal_verification.sha256_file
_card_id = card_flow.make_card_id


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
        return self._controller.runtime.take_image(
            image_id,
            caller_id="agent",
            session_id=self._controller.session_id,
        )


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
        self._turn_index = max(len(session.turns), max(
            (e["turn"] for e in session.entries if isinstance(e.get("turn"), int)), default=0
        ))
        self._turn_started = 0.0
        self._user_text = ""
        self._pending_batch: List[Tuple[str, str, Dict[str, Any]]] = []
        self._held_call: Optional[Dict[str, Any]] = None
        self._current_call: Optional[Tuple[str, str, Dict[str, Any]]] = None
        self._worker: Optional[threading.Thread] = None
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._delta_queue: "queue.Queue[Tuple[Any, ...]]" = queue.Queue()
        self._request_epoch = 0
        self._request_cancel: Optional[CancelToken] = None
        self._request_service: Optional[Tuple[str, str]] = None
        self._turn_identity: Any = None
        self._turn_recipient_key: str = ""
        self._turn_base_tokens: int = 0
        self._turn_settled: bool = False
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
        self._precondition_hold: Optional[Dict[str, Any]] = None
        self._approved_once_call_id: str = ""
        self._deferred: Optional[Dict[str, Any]] = None
        self._read_batch: Optional[read_batch.ReadBatch] = None
        self._read_batch_verify_job: Any = None
        self._batch_seq = 0
        self._last_read_batch_metrics: Optional[Dict[str, Any]] = None
        self._task_token = 0
        self._stream_text = ""
        self._stream_reasoning = ""
        self._goal_card_id = ""
        self._queued_appends: List[Dict[str, Any]] = []
        self._question_supplement: Dict[str, str] = {}
        self._req_decision: Optional[requirements.RequirementDecision] = None
        self._continuation_count = 0
        self._continuation_snapshot: Optional[Dict[str, Any]] = None
        self._notified_events: set = set()
        self._pending_since: float = 0.0
        self._assistant_explained_turn: int = -1
        self._restore_project_cards(session)
        self._hydrate_session_task()
        if hasattr(self.config, "add_listener"):
            try:
                self.config.add_listener(self._on_config_changed)
            except Exception:
                pass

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

    def _save_session_strict(self) -> Tuple[bool, str]:
        """Persist session atomically without swallowing failures (required for write intents)."""
        try:
            self.runtime.sessions_store.save(self.session)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)[:300]

    def _record_entry(self, entry: Mapping[str, Any]) -> None:
        session = self.session
        data = dict(entry)
        data.setdefault("time", time.time())
        data.setdefault("turn", self._turn_index)
        if data.get("kind") in ("user", "tool"):
            data.setdefault("recipient_key", session.recipient_key)
        if data.get("kind") == "tool" and self.task is not None:
            data["task_id"] = self.task.id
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
        card_flow.update_card_order(self._card_order, card["card_id"], reanchor=reanchor, is_update=False)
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
        card_flow.update_card_order(self._card_order, card_id, reanchor=reanchor, is_update=True)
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
        if state in ("waiting_permission", "waiting_question", "waiting_plan", "error", "paused"):
            if previous != state or not self._pending_since:
                self._pending_since = time.time()
        else:
            self._pending_since = 0.0
        if self.task is not None:
            try:
                target = {
                    "idle": self.task.state,
                    "running": TASK_RUNNING,
                    "waiting_permission": WAITING_PERMISSION,
                    "waiting_question": WAITING_ANSWER,
                    "waiting_plan": WAITING_PLAN,
                    "waiting_background": WAITING_BACKGROUND,
                    "paused": PAUSED,
                    "error": (
                        BLOCKED
                        if self.task.stop_code in ("not_authorized", "revoked", "write_unknown", "request_conflict")
                        else PAUSED
                    ),
                }.get(state)
                if state == "idle" and previous == "running" and self.task.state == TASK_RUNNING:
                    assessment = self._assess_completion(
                        reply_text="" if self._assistant_explained_turn != self._turn_index else "delivered",
                        verification=getattr(self, "last_verification", None),
                    )
                    target = assessment.target_state if assessment.target_state != TASK_RUNNING else self.task.state
                if target and target != self.task.state:
                    transition(self.task, target)
                if state in ("idle", "error", "paused"):
                    set_phase(self.task, PHASE_NONE)
                self.session.task = self.task.to_dict()
            except Exception:
                pass
        self._pet()
        self._emit("state", {"previous": previous, "state": state})

    def _ensure_fallback_notice(self, event_key: str, text: str, code: str, next_action: str = "") -> None:
        """Emit one deduplicated Harness explanation when no model explanation accompanied the event."""
        task_id = str(self.task.id) if self.task is not None else ""
        dedupe = (self.session_id, task_id, str(event_key))
        if dedupe in self._notified_events:
            return
        self._notified_events.add(dedupe)
        if self._assistant_explained_turn == self._turn_index and self.last_error == "":
            return
        full_text = str(text or "").strip()
        if next_action:
            full_text = f"{full_text} 下一步：{next_action}" if full_text else f"下一步：{next_action}"
        if self.task is not None and next_action:
            self.task.next_action = str(next_action)[:1000]
            self.session.task = self.task.to_dict()
        self._record_notice(full_text, code=code)

    def pending_attention(self) -> Dict[str, Any]:
        """Single authoritative attention descriptor derived from task and controller state."""
        held = self._held_call if isinstance(self._held_call, Mapping) else None
        card_id = str(held.get("card_id") or "") if held else ""
        if not card_id:
            for cid in reversed(self._card_order):
                card = self.cards.get(cid)
                if isinstance(card, Mapping) and card.get("status") == "open":
                    if card.get("kind") in ("permission", "question", "plan", "choice"):
                        card_id = cid
                        break
        msg_id = ""
        for entry in reversed(list(self.session.entries or ())):
            if not isinstance(entry, Mapping):
                continue
            if card_id and entry.get("card_id") == card_id:
                msg_id = str(entry.get("card_id") or "")
                break
            if entry.get("kind") in ("notice", "assistant"):
                msg_id = str(entry.get("id") or entry.get("card_id") or "")
                break
        return classify_attention(
            self.state,
            task=self.task,
            phase=(self.task.phase if self.task is not None else ""),
            has_active_jobs=bool(self._deferred is not None or self._read_batch is not None),
            session_id=self.session_id,
            title=str(getattr(self.session, "title", "") or ""),
            pending_since=self._pending_since,
            reason=(self.task.reason if self.task is not None else self.last_error),
            next_action=(self.task.next_action if self.task is not None else ""),
            stop_code=(self.task.stop_code if self.task is not None else ""),
            card_id=card_id,
            message_id=msg_id,
        )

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
            "deferred": bool(self._deferred is not None or self._read_batch is not None),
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
            "phase": self.task.phase if self.task is not None else "",
            "stop_code": self.task.stop_code if self.task is not None else "",
            "next_action": self.task.next_action if self.task is not None else "",
            "scope_version": int(getattr(self.task, "scope_version", 1) or 1) if self.task is not None else 1,
            "no_progress": int(getattr(self.task, "no_progress", 0) or 0) if self.task is not None else 0,
            "continuations": int(self._continuation_count),
            "attention": self.pending_attention(),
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
        previous = str(self.session.project_id or "")
        self.session.project_id = pid
        if previous != pid:
            bump = getattr(self.runtime, "bump_binding_generation", None)
            if callable(bump):
                bump(self.session_id)
            if isinstance(self._deferred, dict) and self._deferred.get("name") == "search_project_files":
                self._cancel_deferred("project_changed")
            if self._read_batch is not None and self._read_batch.category == "read_project_file":
                self._invalidate_read_batch("project_changed", settle=True)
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
        result = self.runtime.set_authorization_level(level)
        if result.get("ok") and str(result.get("level") or "") == "ask":
            self._cancel_inflight_request()
        return result

    def _cancel_inflight_request(self) -> None:
        self._request_epoch += 1
        token, self._request_cancel = self._request_cancel, None
        self._request_service = None
        if token is not None:
            token.cancel()

    # ------------------------------------------------------------------ 发送与回合
    def _user_messages(self, session: Session) -> List[Dict[str, str]]:
        messages = []
        count = 0
        for entry in session.entries:
            if entry.get("kind") != "user":
                continue
            count += 1
            if entry.get("recipient_key") != session.recipient_key:
                continue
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

    def _recipient_key_for(self, settings: Any) -> str:
        try:
            pid = str(getattr(settings, "provider_id", "") or "")
            canon = normalize_endpoint(str(getattr(settings, "endpoint", "") or ""))
            return hashlib.sha256(f"{pid}\n{canon}".encode("utf-8")).hexdigest()[:24]
        except Exception:
            return ""

    def _active_config_identity(self) -> Any:
        config = self.config
        try:
            provider = config.current() if hasattr(config, "current") else config.active()
        except Exception:
            provider = None
        if provider is None:
            return None
        pid = str(getattr(provider, "id", "") or "")
        endpoint = str(getattr(provider, "endpoint", "") or "")
        try:
            canon = normalize_endpoint(endpoint)
        except Exception:
            canon = endpoint.strip().rstrip("/")
        model = str(getattr(provider, "model", "") or "").strip()
        cred_gen = 0
        cap_gen = 0
        if hasattr(config, "provider_credential_generation"):
            cred_gen = int(config.provider_credential_generation(pid) or 0)
        if hasattr(config, "provider_capability_generation"):
            cap_gen = int(config.provider_capability_generation(pid) or 0)
        return (pid, canon, model, cred_gen, cap_gen)

    def _identity_for_settings(self, settings: Any) -> Any:
        pid = str(getattr(settings, "provider_id", "") or "")
        endpoint = str(getattr(settings, "endpoint", "") or "")
        try:
            canon = normalize_endpoint(endpoint)
        except Exception:
            canon = endpoint.strip().rstrip("/")
        model = str(getattr(settings, "model", "") or "").strip()
        cred_gen = int(getattr(settings, "credential_generation", 0) or 0)
        cap_gen = int(getattr(settings, "capability_generation", 0) or 0)
        return (pid, canon, model, cred_gen, cap_gen)

    def _active_config_matches_turn(self) -> bool:
        expected = self._turn_identity
        if expected is None:
            return True
        current = self._active_config_identity()
        return current == expected

    def _on_config_changed(self) -> None:
        if self._closed or self._turn is None or self._turn_identity is None:
            return
        if self._active_config_matches_turn():
            return
        # Active recipient, credential, model or capability changed: cancel inflight request and invalidate pending card.
        self._cancelled = True
        self._cancel_inflight_request()
        self._cancel_deferred("revoked")
        self._invalidate_read_batch("revoked", settle=False)
        self._pending_batch = []
        held, self._held_call = self._held_call, None
        if held is not None:
            card_id = held.get("card_id")
            if card_id and card_id in self.cards:
                self._update_card(card_id, status="cancelled", resolved=time.time())
        self._record_notice("模型服务、凭据、模型或能力配置已变更，已取消旧请求。", code="revoked")
        self._close_turn(assistant_text=None, state="idle")
        self._set_state("idle")

    def _effective_capabilities(self, settings: Any = None) -> Any:
        if settings is not None and hasattr(settings, "resolved_capabilities"):
            return settings.resolved_capabilities()
        if hasattr(self.config, "capabilities"):
            try:
                return self.config.capabilities()
            except Exception:
                pass
        return resolve_capabilities("", "https://api.deepseek.com", "deepseek-flash")

    def _offered_tools(self, *, caps: Any = None) -> Dict[str, Any]:
        eff = caps if caps is not None else self._effective_capabilities()
        if not getattr(eff, "tool_calling", True):
            return {}
        extra: Dict[str, Any] = {}
        try:
            for name, entry in self.runtime.catalog().items():
                if entry.get("source") == "plugin" and entry.get("tool") is not None:
                    extra[name] = entry["tool"]
        except Exception:
            extra = {}
        return chat_toolset(
            self.session.work_mode,
            self.builtin,
            oneshot=self.oneshot,
            chat_only=bool(getattr(self.config, "chat_only", False)),
            extra_tools=extra,
            tool_calling=bool(getattr(eff, "tool_calling", True)),
            vision=bool(getattr(eff, "vision", True)),
            include_internal_check=True,
        )

    def _active_project_id(self, session: Session) -> str:
        """Current authoring project from this session only (bound card or tool history)."""
        def valid(value: Any) -> str:
            text = value.strip() if isinstance(value, str) else ""
            return text if PLUGIN_ID_PATTERN.fullmatch(text) else ""

        bound = valid(getattr(session, "project_id", ""))
        if bound:
            return bound
        if session.recipient_contexts or any(e.get("code") == "recipient_switched" for e in session.entries):
            return ""  # Historical cards can belong to another service.
        for card_id in reversed(self._card_order):
            card = self.cards.get(card_id)
            if isinstance(card, Mapping) and card.get("kind") == "plugin":
                found = valid(card.get("project_id"))
                if found:
                    return found
        return infer_session_project_id(session)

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
        question = session.pending_question()
        if record.state in _FINAL_TASK_STATES and not question:
            return
        if question:
            # Reopen only the question. A previous process's Turn, tool batch and
            # permission grants must never be replayed to deliver its answer.
            cid = question["card_id"]
            self.cards[cid] = question
            self._card_order.append(cid)
            self._held_call = {"name": "ask_user", "card_id": cid, "restored": True}
            self.state = "waiting_question"
            self._pending_since = float(question.get("time") or time.time())
            record.state = WAITING_ANSWER
            record.reason = "等待回答上次提出的问题"
            session.task = record.to_dict()
        elif record.state != PAUSED:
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

    @property
    def restored_question(self) -> bool:
        return bool(self._held_call and self._held_call.get("restored"))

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

    def _before_side_effect(
        self,
        name: str,
        args: Mapping[str, Any],
        *,
        strict: bool = False,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Persist write intent and durable operation entry before a side effect.

        Returns ``(intent_id, op_id, persist_error)``.  When ``strict=True`` and
        durable persistence fails, the caller MUST abort the write.
        """
        if self.task is None or not is_write(name, args) or not isinstance(args, Mapping):
            return None, None, None
        before_pages: List[str] = []
        intent = {
            "kind": "intent", "id": "intent-" + uuid.uuid4().hex[:8], "tool": str(name),
            "digest": self._digest_value(dict(args)), "time": time.time(),
            "scope": int((self.task.usage or {}).get("scope_version", 1) or 1),
            "status": "started",
        }
        if name in ("export_1d", "export_map"):
            intent["filename"] = str(args.get("filename") or "")
        if name in ("write_project_file", "edit_project_file", "delete_project_file"):
            intent["project_id"] = str(args.get("project_id") or "")
            intent["path"] = str(args.get("path") or "")
            if name == "edit_project_file":
                intent["old_file_digest"] = str(args.get("baseline") or "")
                intent["request_id"] = str(args.get("request_id") or "")
            if name == "write_project_file" and isinstance(args.get("content"), str):
                intent["content_sha256"] = hashlib.sha256(args["content"].encode("utf-8")).hexdigest()
        if name in ("create_result", "run_selection_edc", "manage_view", "operate_control", "commit_result"):
            intent["source_id"] = str(args.get("source_id") or "")
            intent["page_id"] = str(args.get("page_id") or "")
            if args.get("title"):
                intent["title"] = str(args.get("title") or "")[:200]
            workspace = getattr(self.runtime, "workspace", None)
            if workspace is not None:
                try:
                    pages = [str(getattr(item, "page_id", "") or "")
                             for item in (workspace.list_pages() or ())]
                    if intent["source_id"]:
                        pages = [str(getattr(item, "page_id", "") or "")
                                 for item in (workspace.list_pages() or ())
                                 if str(getattr(item, "source_id", "") or "") == intent["source_id"]]
                    before_pages = pages[:256]
                    intent["before_pages"] = before_pages
                except Exception:
                    pass
        op_entry = operation_history.record_intent(
            self.task, name, args, before_pages=before_pages
        )
        op_id = str(op_entry["op_id"]) if op_entry is not None else None
        if op_id:
            intent["op_id"] = op_id
        self.task.pending.append(intent)
        if len(self.task.pending) > 32:
            keep = [item for item in self.task.pending
                    if not (isinstance(item, Mapping) and item.get("kind") == "intent")
                    or item.get("status") == "unverified"]
            intents = [item for item in self.task.pending
                       if isinstance(item, Mapping) and item.get("kind") == "intent"]
            self.task.pending = keep + intents[-16:]
        self.session.task = self.task.to_dict()
        if strict:
            saved_ok, save_err = self._save_session_strict()
            if not saved_ok:
                # Roll back in-memory pending entries since nothing executed.
                try:
                    self.task.pending.remove(intent)
                except ValueError:
                    pass
                if op_id and isinstance(self.task.operations, list):
                    self.task.operations = [o for o in self.task.operations if o.get("op_id") != op_id]
                self.session.task = self.task.to_dict()
                return None, None, save_err
            return str(intent["id"]), op_id, None
        self._save_session()
        return str(intent["id"]), op_id, None

    def _note_project_edit_commit(
        self,
        project_id: str,
        path: str,
        old_digest: str,
        expected_new_digest: str,
        request_id: str,
    ) -> None:
        if self.task is None:
            return
        for entry in reversed(self.task.pending):
            if (isinstance(entry, dict) and entry.get("kind") == "intent"
                    and entry.get("tool") == "edit_project_file"
                    and entry.get("project_id") == project_id
                    and entry.get("path") == path
                    and (not request_id or entry.get("request_id") == request_id)):
                entry["old_file_digest"] = old_digest
                entry["expected_new_digest"] = expected_new_digest
                self.session.task = self.task.to_dict()
                self._save_session()
                return

    def _clear_intent(self, intent_id: Optional[str], result: Any, name: str,
                      args: Mapping[str, Any], *, op_id: Optional[str] = None) -> bool:
        if self.task is None:
            return True
        if op_id:
            operation_history.settle_operation(self.task, op_id, result, tool=name, args=args)
        if not intent_id:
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
        has_partial_effect = isinstance(result, Mapping) and bool(
            result.get("page_registered") is True
            or result.get("view_opened") is True
            or result.get("focused") is True
            or result.get("partial") is True
        )
        if has_partial_effect:
            # Partial effect is confirmed — clear unknown intent so we never re-create!
            self.task.pending.remove(item)
            self.session.task = self.task.to_dict()
            return True
        if code in operation_history.NO_SIDE_EFFECT_CODES or executed is False:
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
        if tool == "edit_project_file":
            project_id = str(item.get("project_id") or "")
            path = str(item.get("path") or "")
            expected_new = str(item.get("expected_new_digest") or "")
            if not project_id or not path or not expected_new:
                return False, None
            verifier = getattr(self.runtime, "verify_pending_project_edit", None)
            if not callable(verifier):
                return False, None
            try:
                outcome = verifier(project_id, path, expected_new)
            except Exception:
                return False, None
            if isinstance(outcome, Mapping) and outcome.get("confirmed"):
                return True, {
                    "tool": tool,
                    "facts": {
                        "project_id": project_id,
                        "path": path,
                        "file_digest": expected_new,
                        "revision": outcome.get("revision"),
                    },
                    "refs": [path],
                    "scope": scope,
                    "summary": "核对文件与修订快照后确认已写入：" + path,
                }
            return False, None
        if tool in ("write_project_file", "delete_project_file"):
            project_id = str(item.get("project_id") or "")
            path = str(item.get("path") or "")
            if not project_id or not path:
                return False, None
            try:
                read = self.runtime.execute_tool("read_project_file", {
                    "project_id": project_id, "path": path,
                }, session_id=self.session_id, record_call=False)
            except Exception:
                read = None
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
            expected_page_id = str(item.get("page_id") or "")
            expected_title = str(item.get("title") or "")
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
                # Never misclaim an unrelated concurrent page merely because it is new:
                # require at least one positive attribute match (explicit source_id,
                # matching parent_page_id provenance, or matching title).
                prov = getattr(page, "provenance", None)
                prov_parent = str(prov.get("parent_page_id") or "") if isinstance(prov, Mapping) else ""
                page_title_val = str(getattr(page, "title", "") or "")
                has_match = bool(
                    (expected_page_id and prov_parent == expected_page_id)
                    or (expected_title and page_title_val == expected_title)
                    or (source_id and str(getattr(page, "source_id", "") or "") == source_id and len(pages) - len(before) == 1)
                )
                if has_match:
                    new.append(page_id)
            if len(new) == 1:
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
            op_id = str(item.get("op_id") or "")
            if ok:
                if op_id:
                    operation_history.reconcile_operation(
                        task, op_id, confirmed=True,
                        artifacts=list((evidence or {}).get("refs") or ()),
                        summary=str((evidence or {}).get("summary") or ""),
                    )
                # Lift dependency blocks for this confirmed resource so dependent B/D can resume.
                if isinstance(task.retry_state, dict) and task.retry_state:
                    from .recovery import Recovery as _Recovery, resource_keys as _rkeys
                    _tmp_rec = _Recovery(task.retry_state)
                    _tmp_rec.clear_resource_block(_rkeys(str(item.get("tool") or ""), item))
                    task.retry_state = _tmp_rec.export_state()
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
                if op_id:
                    operation_history.reconcile_operation(task, op_id, confirmed=False)
                label = item.get("filename") or item.get("path") or item.get("page_id") or item.get("tool")
                unresolved.append(str(item.get("tool") or "") + "：" + str(label or "") + " 待核对")
        self.session.task = task.to_dict()
        return recovered, unresolved

    def _switch_needed(self, key: str) -> bool:
        session = self.session
        if session.recipient_key:
            return session.recipient_key != key
        return bool(session.saved and (session.messages or session.turns))

    def _select_recipient(self, key: str) -> None:
        session = self.session
        if not self._switch_needed(key):
            session.recipient_key = key
            return
        returning = key in session.recipient_contexts
        session.select_recipient(key)
        if self.task is not None and hasattr(self.runtime, "clear_task_artifacts"):
            self.runtime.clear_task_artifacts(self.session_id, self.task.id)
        self.task = None
        self._pending_intent_directives.clear()
        self._queued_appends.clear()
        self._cancelled_steps.clear()
        self._question_supplement.clear()
        self._view_confirm = None
        self._blank_view_consented = False
        self._view_switch_consented = False
        self._hydrate_session_task()
        self._record_notice(
            "已切回原模型服务，恢复该服务的对话与任务。" if returning else
            "已切换模型服务接收方，新服务从新消息开始。切回原服务可恢复之前的上下文。",
            code="recipient_restored" if returning else "recipient_switched",
        )

    def _handoff_required(self) -> _BoolDict:
        message = "当前服务没有这段上下文。请切回原服务，或确认要交给新服务的任务内容。"
        self._notice(message, "handoff_required")
        from .export import redact_text

        task = self.session.task or {}
        lines = ["请接续任务，先核对当前进度和已有成果。", "目标：" + str(task.get("goal") or "")]
        for item in self._user_messages(self.session)[-3:]:
            text = item["text"]
            if text != task.get("goal") and not intent_module.is_resume_command(text):
                lines.append("近期要求：" + text[:600])
        for field in ("constraints", "decisions"):
            lines.extend(str(v) for v in (task.get(field) or [])[-12:])
        if self.session.project_id:
            lines.append("工程：" + self.session.project_id)
        settings = self.config.settings()
        provider = self.config.current()
        return _BoolDict(ok=False, error_code="handoff_required", message=message,
                         service=str(getattr(provider, "name", "") or settings.model),
                         recipient=self._recipient_key_for(settings), session_id=self.session_id,
                         draft=redact_text("\n".join(lines))[:6000])

    def send_handoff(self, text: str, recipient: str, session_id: str) -> _BoolDict:
        """Only user-reviewed text crosses the boundary, never old authorizations."""
        try:
            key = self._recipient_key_for(self.config.settings())
        except Rejected:
            key = ""
        if (not text.strip() or self._closed or self._turn is not None or session_id != self.session_id
                or not recipient or recipient != key
                or not self._switch_needed(recipient)):
            return failure("stale_target", message="会话或模型服务已变化，请重新确认。")
        self._restorable_pending = False
        self._reset_runtime_only_keep_task()
        self.skills = []
        self.builtin = None
        self.oneshot = False
        self._select_recipient(recipient)
        return self.send(text)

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
        continuing = intent_module.is_resume_command(prompt_text)
        precond = self._precondition_hold
        if (isinstance(precond, dict) and precond.get("status") == "open"
                and self.task is not None and self.task.state not in _FINAL_TASK_STATES):
            if continuing:
                card_id = str(precond.get("card_id") or "")
                card = self.cards.get(card_id) or {}
                self._notice(
                    str(card.get("context") or "当前仍有待补齐的执行条件，请在卡片中选择目录或跳过。"),
                    "precondition_pending",
                )
                return _BoolDict(
                    ok=True, handled="precondition_pending",
                    card_id=card_id, task_id=self.task.id,
                    state=self.state, session_id=self.session_id,
                )
        if self.restored_question:
            if self._is_plain_cancel_phrase(prompt_text):
                return self.restore_end()
            if continuing:
                return self.restore_continue()
            card_id = self._held_call["card_id"]
            questions = self.cards[card_id]["questions"]
            if len(questions) == 1 and questions[0].get("allow_text"):
                return self.answer_question(card_id, {questions[0]["id"]: {"text": prompt_text}})
            self._supplement_open_question(prompt_text)
            return _BoolDict(ok=True, handled="question_supplement", state=self.state)
        if continuing and self._turn is None and (self._restorable_pending or
                (self.task is not None and self.task.state in (PAUSED, BLOCKED) and not self.paused)):
            self._restorable_pending = True
            result = self.restore_continue()
            if wait and result.get("ok"):
                self.wait_idle(timeout=timeout)
            return result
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
            details = getattr(exc, "details", None) or {}
            detail_msg = str(details.get("message") or "")
            notice = (
                f"模型配置不可用：{detail_msg}"
                if isinstance(exc, CapabilityError) and detail_msg
                else ("尚未配置可用的模型服务：" + str(exc.code) + (f"（{detail_msg}）" if detail_msg else ""))
            )
            self._record_notice(notice, code=str(exc.code))
            self._set_state("error")
            return failure(str(exc.code), message=detail_msg or "请先在设置中配置模型服务。")
        caps = self._effective_capabilities(settings)
        if not caps.tool_calling and (session.work_mode == "authoring" or self.builtin in ("plan", "goal")):
            msg = "当前模型未启用工具调用，无法执行插件制作、计划或目标任务。请在「设置 → Agent → 模型服务」中启用工具调用或切换模型。"
            self.last_error = "tools_unavailable"
            self._record_notice(msg, code="tools_unavailable")
            self._set_state("error")
            return failure("tools_unavailable", message=msg)
        key = self._recipient_key_for(settings)
        if continuing and self._switch_needed(key) and key not in session.recipient_contexts:
            return self._handoff_required()
        self._select_recipient(key)
        if self._restorable_pending:
            if continuing:
                result = self.restore_continue()
                if wait and result.get("ok"):
                    self.wait_idle(timeout=timeout)
                return result
            return failure("restore_pending", message="此服务有未完成的任务，请先继续或结束任务。")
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
        caps = self._effective_capabilities(settings)
        tool_calling = bool(caps.tool_calling)
        vision = bool(caps.vision)
        current_rkey = self._recipient_key_for(settings)
        if self._switch_needed(current_rkey):
            raise Rejected("handoff_required")
        raw_history = clean_history(list(session.messages or []))
        history = raw_history if tool_calling else strip_tool_history(raw_history)
        user_messages = self._user_messages(session) if tool_calling else []
        prompt_task = (self.task.to_dict() if self.task is not None else session.task) if tool_calling else None
        prompt_project = self._project_summary(session) if tool_calling else None
        prompt_target = self._target_binding(session) if tool_calling else None
        if not tool_calling:
            self._record_notice("当前为仅文字问答模式（模型未启用工具调用）。", code="text_only")
        chosen = self._offered_tools(caps=caps)
        prompt = prompts.compose(
            session.work_mode,
            self.builtin,
            skills=self._selected_skills(),
            task=prompt_task,
            tool_names=chosen.keys(),
            oneshot=self.oneshot,
            chat_only=bool(getattr(self.config, "chat_only", False)) or not tool_calling,
            project=prompt_project,
            user_messages=user_messages,
            target_binding=prompt_target,
            tool_calling=tool_calling,
            vision=vision,
        )
        directives = [item for item in self._pending_intent_directives if str(item).strip()]
        self._pending_intent_directives = []
        if directives and tool_calling:
            prompt += "\n\n用户指令（本轮适用）：\n" + "\n".join("- " + str(item) for item in directives)
        user_context = int(getattr(self.config, "context_tokens", 1_000_000) or 1_000_000)
        user_context = min(max(user_context, MIN_CONTEXT), MAX_CONTEXT)
        context = int(caps.effective_context(user_context))
        steps = int(getattr(self.config, "steps", 0) or 0)
        session_limit = int(getattr(self.config, "session_tokens", 0) or 0)
        remaining_budget = max(1, session_limit - int(session.tokens or 0)) if session_limit > 0 else 0
        focus_obj = (
            {"mode": "text_only"}
            if not tool_calling
            else {
                "session_id": session.id,
                "work_mode": session.work_mode,
                "project_id": self._active_project_id(session),
                "target": session.target,
            }
        )
        turn = Turn(
            settings,
            chosen,
            prompt_text,
            effort=self.effort,
            focus=focus_obj,
            history=history,
            steps=steps,
            budget=remaining_budget,
            context=context,
            instruction=prompt,
            capabilities=caps,
        )
        self._turn = turn
        self._turn_identity = self._identity_for_settings(settings)
        self._turn_recipient_key = current_rkey
        self._turn_base_tokens = int(session.tokens or 0)
        self._turn_settled = False
        self._user_text = prompt_text
        self._pending_batch = []
        self._req_decision = None
        self._read_batch = None
        self._read_batch_verify_job = None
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
            prior = session.task if intent_module.is_resume_command(prompt_text) and isinstance(session.task, Mapping) else {}
            prior_state = str(prior.get("state") or "") if prior else ""
            if prior and prior_state not in _FINAL_TASK_STATES:
                self.task = TaskRecord.from_dict(dict(prior))
                self.task.session_id = session.id
                self.task.work_mode = session.work_mode
            else:
                self.task = TaskRecord(
                    session_id=session.id,
                    work_mode=session.work_mode,
                    builtin=self.builtin,
                    skills=list(self.skills),
                    goal=str(prior.get("goal") or prompt_text) if prior else prompt_text,
                    constraints=list(prior.get("constraints") or []) if prior else [],
                    decisions=list(prior.get("decisions") or []) if prior else [],
                )
            if self.task.retry_state:
                try:
                    turn.recovery.load_state(self.task.retry_state)
                except Exception:
                    pass
            try:
                transition(self.task, TASK_RUNNING, "开始任务" if not prior else "继续原任务")
            except Exception:
                pass
        else:
            if isinstance(getattr(self.task, "retry_state", None), Mapping) and self.task.retry_state:
                try:
                    turn.recovery.load_state(self.task.retry_state)
                except Exception:
                    pass
            self.task.work_mode = session.work_mode
            self.task.builtin = self.builtin
            self.task.skills = list(self.skills)
            if self.task.state in (PAUSED, BLOCKED):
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
    def _current_service_key(self) -> Optional[Tuple[str, str]]:
        try:
            active = self.config.active()
        except Exception:
            return None
        if active is None:
            return None
        endpoint = str(getattr(active, "endpoint", "") or "")
        model = str(getattr(active, "model", "") or "")
        return (endpoint, model) if endpoint or model else None

    def _start_request(self) -> None:
        turn = self._turn
        if turn is None or self._cancelled or self._closed:
            return
        transport = self.transport
        if transport is None:
            from .deepseek import stream as transport
        self._request_epoch += 1
        epoch = self._request_epoch
        token = CancelToken()
        self._request_cancel = token
        expected_service = (str(turn.settings.endpoint), str(turn.settings.model))
        self._request_service = expected_service
        holder: Dict[str, Any] = {"epoch": epoch}

        def _guard() -> bool:
            if self._closed or self._cancelled or token.cancelled or epoch != self._request_epoch:
                return False
            if not self._active_config_matches_turn():
                return False
            current = self._current_service_key()
            if current is not None and current != expected_service:
                return False
            return True

        def _on_delta(name: str, delta: str) -> None:
            if epoch != self._request_epoch or self._cancelled or token.cancelled:
                return
            try:
                self._delta_queue.put((epoch, str(name), str(delta)))
            except Exception:
                pass

        def _worker() -> None:
            try:
                started = time.time()
                holder["response"] = turn.request(
                    on_delta=_on_delta,
                    transport=transport,
                    cancel_token=token,
                    guard=_guard,
                )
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
                item = self._delta_queue.get_nowait()
            except queue.Empty:
                break
            if len(item) == 3:
                epoch, name, delta = item
                if epoch != self._request_epoch or self._cancelled:
                    continue
            else:
                name, delta = item
            if name == "reasoning_content":
                self._stream_reasoning += delta
            else:
                self._stream_text += delta
            self._emit("delta", {"kind": name, "text": delta})
        self._pump_deferred()
        self._pump_read_batch()
        self._pump_conflict_wait()

    def tick(self) -> None:
        if self._closed:
            return
        self._pump_deltas()
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        epoch = result.get("epoch")
        if epoch is not None and epoch != self._request_epoch:
            # Drop stale responses from a cancelled or previous turn/request.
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
            self._req_decision = None
            if (self.task is not None
                    and self.task.stop_code == "verification_protocol_limit"
                    and self._turn is not None):
                assessment = self._assess_completion(verification=getattr(self, "last_verification", None))
                if assessment.satisfied:
                    self.task.stop_code = ""
                    self._close_turn(assistant_text="已核对可信证据满足全部要求，任务完成。", state="idle")
                    self._set_state("idle")
                    return
                self._close_turn(assistant_text=None, state="paused")
                self._set_state("paused")
                return
            if self._pause_after_batch:
                self._pause_after_batch = False
                if self.task is not None and self.task.state == TASK_RUNNING:
                    try:
                        transition(self.task, DONE, "已提交确认卡，本轮结束")
                    except Exception:
                        pass
                    self.session.task = self.task.to_dict()
                self._close_turn(assistant_text=None, state="idle")
                self._set_state("idle")
                return
            self._start_request()
            return
        # Mandatory requirement check before any read batch or serial dispatch.
        enforced_check = bool(requirements.INTERNAL_CHECK_TOOL_NAME in getattr(turn, "tools", {}))
        self._req_decision = requirements.evaluate_batch(
            self.task,
            self._pending_batch,
            enforced=enforced_check,
        )
        if self._req_decision.checked_record is not None:
            requirements.apply_check_record(self.task, self._req_decision.checked_record)
            if self.task is not None:
                self.session.task = self.task.to_dict()
                self._save_session()
        if (not self._req_decision.blocked_call_ids
                and not self._req_decision.check_call_errors
                and not any(n == requirements.INTERNAL_CHECK_TOOL_NAME for _c, n, _a in self._pending_batch)):
            if self._try_start_read_batch():
                return
        self._continue_batch()

    def _handle_error(self, exc: Exception) -> None:
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        details = getattr(exc, "details", None)
        message = ""
        reason = ""
        next_action = ""
        if isinstance(details, Mapping):
            reason = str(details.get("reason") or "")
            message = str(details.get("message") or reason or "")
            next_action = str(details.get("next_action") or "")
        self.last_error = code
        if self.task is not None:
            self.task.stop_code = code[:64]
            if next_action:
                self.task.next_action = next_action[:1000]
            self.session.task = self.task.to_dict()
        # Distinguish explicit user cancellation/refusal from authorization/binding/system errors.
        if code in ("cancelled", "declined", "plan_declined", "image_declined") or (
            code == "not_authorized" and reason in ("user_declined", "declined")
        ):
            default_text = {
                "cancelled": "已按你的要求停止当前任务。",
                "declined": "你已拒绝该操作，未执行。",
                "plan_declined": "你已拒绝该计划，未执行。",
                "image_declined": "未发送图片，已继续保留当前会话。",
                "not_authorized": "你已拒绝该操作，未执行。",
            }.get(code, "已取消或拒绝该操作。")
            text = default_text if not message else message
            self._record_notice(text, code=code)
            self._close_turn(assistant_text=None, state="idle")
            self._set_state("idle")
            return
        if code in ("not_authorized", "revoked"):
            hint = next_action or (
                "请核对当前会话绑定的工程/数据目标与授权设置后再继续。"
                if code == "not_authorized"
                else "当前授权或模型配置已变更，请确认后重新发起。"
            )
            detail_part = f"（{message}）" if message else ""
            label = "权限或目标校验未通过" if code == "not_authorized" else "授权或配置已撤销"
            self._record_notice(f"{label}：{code}{detail_part} 下一步：{hint}", code=code)
            if self.task is not None:
                self.task.next_action = hint[:1000]
                self.task.reason = (message or label)[:2000]
                self.session.task = self.task.to_dict()
            self._close_turn(assistant_text=None, state="error")
            self._set_state("error")
            self._pet("error")
            return
        hint = next_action or (
            "写入状态尚未确认，请先检查已有产物与操作记录后再决定下一步。"
            if code == "write_unknown"
            else "请检查错误原因后点击继续或重新发送指令。"
        )
        text = f"请求未完成：{code}" + (f"（{message}）" if message else "") + f" 下一步：{hint}"
        if self.task is not None:
            self.task.next_action = hint[:1000]
            self.task.reason = (message or code)[:2000]
            self.session.task = self.task.to_dict()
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
                if self._turn_recipient_key:
                    report["recipient_key"] = self._turn_recipient_key
                session.turns.append(report)
                if not self._turn_settled:
                    self._turn_settled = True
                    session.tokens = self._turn_base_tokens + int(turn.tokens or 0)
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
        # Persist the terminal state before notifying observers or starting queued work.
        if self.task is not None and self.task.state not in _FINAL_TASK_STATES:
            assessment = self._assess_completion(
                reply_text=str(assistant_text or "") or (
                    "delivered" if self._assistant_explained_turn == self._turn_index and state == "idle" else ""
                ),
                verification=getattr(self, "last_verification", None),
                cancelled=bool(self._cancelled),
                paused=(state == "paused" or bool(self.paused)),
                error_code=(str(self.task.stop_code or self.last_error or "error") if state == "error" else ""),
            )
            if self._cancelled:
                self.task.stop_code = self.task.stop_code or "user_stopped"
                transition(self.task, STOPPED, self.last_error or "用户已停止任务")
            elif state == "error":
                hard_block = self.task.stop_code in (
                    "not_authorized", "revoked", "write_unknown", "request_conflict"
                )
                target_error_state = BLOCKED if hard_block else PAUSED
                transition(self.task, target_error_state, self.last_error or "请求中断")
            elif assessment.target_state in (WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN, WAITING_BACKGROUND):
                if self.task.state == TASK_RUNNING:
                    transition(self.task, PAUSED, assessment.reason or "仍有待处理事项")
            elif assessment.target_state == BLOCKED:
                transition(self.task, BLOCKED, assessment.reason or "存在受阻或待核实操作")
            elif assessment.target_state == DONE and self.task.state == TASK_RUNNING:
                transition(self.task, DONE, assessment.reason or "本轮任务完成")
            elif not assessment.satisfied and self.task.state == TASK_RUNNING:
                # Never silently convert an unsatisfied task with remaining gaps to DONE on idle close.
                if assessment.executable_gaps or assessment.pending_waits or assessment.unverified_items:
                    transition(self.task, PAUSED, assessment.reason or "仍有待处理事项")
                elif assistant_text and not assessment.blocked_items:
                    transition(self.task, DONE, "本轮任务完成")
            set_phase(self.task, PHASE_NONE)
            if self.task.state in _FINAL_TASK_STATES and hasattr(self.runtime, "clear_task_artifacts"):
                self.runtime.clear_task_artifacts(self.session_id, self.task.id)
            self.session.task = self.task.to_dict()
        self._save_session()
        self._turn = None
        self._turn_identity = None
        self._turn_recipient_key = ""
        self._turn_settled = True
        self._pending_batch = []
        self._req_decision = None
        self._read_batch = None
        self._read_batch_verify_job = None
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
        workspace = getattr(self.runtime, "workspace", None)
        report = goal_verification.verify_turn_outcomes(
            list(self.session.entries or ()),
            turn_id=getattr(self, "_turn_index", None),
            session_id=self.session_id,
            get_page=(workspace.get_page if workspace is not None else None),
            live_page_state=(self.runtime._live_page_state if hasattr(self.runtime, "_live_page_state") else None),
            unresolved_conflicts_for=(
                self.runtime.unresolved_conflicts_for
                if hasattr(self.runtime, "unresolved_conflicts_for")
                else None
            ),
        )
        self.last_verification = report
        if report["mismatches"]:
            self._notice("写后核对发现实际产物与回执不一致，请重新查证。", "verification_mismatch")
            self._record_error("verification", {"error_code": "verification_mismatch", "mismatches": report["mismatches"]})
        if report["disputes"]:
            self._notice(goal_verification.format_dispute_notice(report["disputes"]), "review_dispute")
        return report

    def _assess_completion(
        self,
        *,
        reply_text: str = "",
        verification: Optional[Mapping[str, Any]] = None,
        cancelled: bool = False,
        paused: bool = False,
        error_code: str = "",
        has_executable_independent_work: bool = False,
    ) -> task_completion.CompletionAssessment:
        """Single authoritative completion judgment shared across cards, loop, and state."""
        held = self._held_call if isinstance(self._held_call, Mapping) else None
        held_name = str(held.get("name") or "") if held else ""
        precond_open = isinstance(self._precondition_hold, Mapping) and self._precondition_hold.get("status") == "open"
        waiting_question = (self.state == "waiting_question" or held_name == "ask_user" or precond_open)
        waiting_permission = (self.state == "waiting_permission" or held_name == "permission")
        waiting_plan = (self.state == "waiting_plan" or bool(getattr(self, "plan_pending", False)))
        waiting_background = (
            self.state == "waiting_background"
            or self._deferred is not None
            or self._read_batch is not None
        )
        return task_completion.assess_completion(
            self.task,
            evidence=self._current_evidence(),
            reply_text=reply_text,
            verification=verification,
            waiting_question=waiting_question,
            waiting_permission=waiting_permission,
            waiting_plan=waiting_plan,
            waiting_background=waiting_background,
            cancelled=cancelled,
            paused=paused,
            error_code=error_code,
            session_id=self.session_id,
            measure_store=getattr(self.runtime, "_measure_results", {}) or {},
            review_store=getattr(self.runtime, "_reviews", {}) or {},
            conflicts=getattr(self.runtime, "_unresolved_conflicts", {}) or {},
            page_revision=(self.runtime.page_revision if hasattr(self.runtime, "page_revision") else None),
            has_executable_independent_work=has_executable_independent_work,
        )

    def _remaining_deliverable_gaps(
        self,
        verification: Optional[Mapping[str, Any]] = None,
        *,
        reply_text: str = "",
    ) -> List[str]:
        """Delegate gap calculation to the unified task completion assessment."""
        assessment = self._assess_completion(reply_text=reply_text, verification=verification)
        return list(assessment.executable_gaps)

    def _finish_reply(self, text: str) -> None:
        reasoning = (self._stream_reasoning or self._reasoning_from_response()).strip()
        if reasoning:
            self._record_entry({"kind": "reasoning", "text": reasoning[:200000]})
        if str(text or "").strip():
            self._assistant_explained_turn = self._turn_index
        verification = self._verify_turn_outcomes()
        if self.task is not None and self.task.builtin == "goal":
            self._evaluate_goal_reply_text(str(text), verification=verification)
        # Safe autonomous continuation for action tasks with concrete remaining gaps.
        if (
            self.task is not None
            and self._turn is not None
            and not self._cancelled
            and not self.paused
            and not self._pause_after_batch
            and self._held_call is None
            and self._read_batch is None
            and self._deferred is None
            and self.task.builtin is None
            and not getattr(self.task, "open_questions", None)
        ):
            gaps = self._remaining_deliverable_gaps(verification, reply_text=str(text))
            if gaps:
                if self._continuation_snapshot is not None:
                    if is_progress(self._continuation_snapshot, self.task):
                        self.task.no_progress = 0
                    else:
                        self.task.no_progress = int(self.task.no_progress or 0) + 1
                self._continuation_snapshot = self.task.to_dict()
                if int(self.task.no_progress or 0) >= 3:
                    self.task.stop_code = "no_progress"
                    self.task.reason = "连续 3 轮续跑无实质进展，已暂停。"
                    self.task.next_action = "请检查剩余事项与已有证据后决定继续或调整目标。"
                    self.session.task = self.task.to_dict()
                    self._record_notice(
                        "任务连续 3 轮无实质进展，已暂停。剩余项：" + "；".join(gaps[:5]),
                        code="no_progress",
                    )
                    self._close_turn(assistant_text=text, state="error")
                    self._set_state("paused")
                    return
                self._continuation_count += 1
                set_phase(self.task, PHASE_CONTINUING)
                self.session.task = self.task.to_dict()
                prompt_msg = (
                    "任务仍有未完成的交付项或核对缺口，请继续处理剩余部分并核实证据（不要重复已完成的操作）：\n"
                    + "\n".join(f"- {g}" for g in gaps[:8])
                )
                try:
                    self._turn.messages.append({"role": "user", "content": prompt_msg})
                    self._start_request()
                    return
                except Exception:
                    pass
        self._continuation_snapshot = None
        self._continuation_count = 0
        self._close_turn(assistant_text=text, state="idle")
        self._set_state("idle")
        self._start_queued_turn()

    # ------------------------------------------------------------------ 批处理
    def _execute_tool(self, name: str, args: Mapping[str, Any], *, override_conflict: bool = False) -> Dict[str, Any]:
        """顶层工具调用：写前持久化意图与逻辑去重，写后记录实际效果。"""
        if self.task is not None and is_write(name, args) and isinstance(args, Mapping):
            dup_action, existing_op = operation_history.check_duplicate(self.task, name, args)
            if dup_action == "conflict":
                return failure(
                    "request_conflict",
                    executed=False,
                    message="request_id 已用于参数不同的另一次操作；请换用新的 request_id。",
                )
            if dup_action == "reuse" and existing_op is not None:
                same_req = bool(
                    args.get("request_id")
                    and str(existing_op.get("request_id") or "").strip() == str(args.get("request_id") or "").strip()
                )
                return operation_history.build_reuse_receipt(existing_op, exact=same_req)
            if dup_action == "unknown" and existing_op is not None:
                return failure(
                    "write_unknown",
                    executed=False,
                    op_id=str(existing_op.get("op_id") or ""),
                    message="相同写入操作结果尚未核实，请先只读核对，禁止重做。",
                )
        intent_id, op_id, persist_err = self._before_side_effect(name, args, strict=is_write(name, args))
        if persist_err is not None:
            return failure(
                "intent_persist_failed",
                executed=False,
                message=f"无法可靠保存写入意图，已取消执行：{persist_err}",
            )
        result: Any = None
        try:
            result = self.runtime.execute_tool(
                name, args, session_id=self.session_id,
                conflict_override=bool(override_conflict),
                record_call=False,
                task_id=(str(self.task.id) if self.task is not None else ""),
            )
        except Rejected as exc:
            result = exc.receipt()
        except Exception as exc:  # noqa: BLE001
            result = failure("action_failed", message=str(exc)[:300], executed=False)
        finally:
            try:
                self._clear_intent(intent_id, result, name, args, op_id=op_id)
                if intent_id or op_id:
                    # Save settled outcome strictly; if saving fails after execution,
                    # the previously-persisted in_progress intent on disk remains intact
                    # so recovery will treat it as unknown and never re-execute.
                    self._save_session_strict()
            except Exception:
                pass
        return dict(result) if isinstance(result, Mapping) else {}

    def _continue_batch(self) -> None:
        if self._closed or self._cancelled:
            return
        if self.state in ("waiting_permission", "waiting_question", "waiting_plan"):
            return
        if not self._pending_batch:
            self._req_decision = None
            if (self.task is not None
                    and self.task.stop_code == "verification_protocol_limit"
                    and self._turn is not None):
                assessment = self._assess_completion(verification=getattr(self, "last_verification", None))
                if assessment.satisfied:
                    self.task.stop_code = ""
                    self._close_turn(assistant_text="已核对可信证据满足全部要求，任务完成。", state="idle")
                    self._set_state("idle")
                    return
                self._close_turn(assistant_text=None, state="paused")
                self._set_state("paused")
                return
            if self._pause_after_batch:
                self._pause_after_batch = False
                if self.task is not None and self.task.state == TASK_RUNNING:
                    try:
                        transition(self.task, DONE, "已提交确认卡，本轮结束")
                    except Exception:
                        pass
                    self.session.task = self.task.to_dict()
                self._close_turn(assistant_text=None, state="idle")
                self._set_state("idle")
                return
            self._start_request()
            return
        call_id, name, args = self._pending_batch.pop(0)
        self._current_call = (call_id, name, args)
        self._last_call_started = time.time()
        session = self.session
        if self._turn is not None and not self._active_config_matches_turn():
            self._handle_error(Rejected("revoked", message="模型服务或配置已变更，已停止工具执行。"))
            return
        if self._turn is not None:
            caps = getattr(self._turn, "capabilities", None)
            if caps is not None:
                if not caps.tool_calling:
                    result = failure("unexpected_tools", executed=False, message="当前模型未启用工具调用，未执行。")
                    self._finish_call(call_id, name, args, result)
                    return
                if name == "observe_plot" and not caps.vision:
                    result = failure("image_declined", executed=False, message="当前模型未启用视觉，不能观察图像。")
                    self._finish_call(call_id, name, args, result)
                    return
                if name == "preview" and args.get("image") and (
                    not caps.vision or getattr(self._turn, "_image_declined", False)
                ):
                    result = failure("image_declined", executed=False, message="本轮不允许生成或发送预览图。")
                    self._finish_call(call_id, name, args, result)
                    return
                if name == "measure" and not caps.vision and any(k in args for k in ("image_id", "panel", "region")):
                    result = failure("image_declined", executed=False, message="当前模型未启用视觉，不能按图定位。")
                    self._finish_call(call_id, name, args, result)
                    return
            if name not in self._turn.tools:
                result = failure("unexpected_tools", executed=False, message=f"未向模型提供工具 {name}，未执行。")
                self._finish_call(call_id, name, args, result)
                return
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
        # Internal requirement check tool: never dispatched to runtime or external MCP.
        if name == requirements.INTERNAL_CHECK_TOOL_NAME:
            req_dec = self._req_decision
            if req_dec is not None and call_id in req_dec.check_call_errors:
                receipt = req_dec.check_call_errors[call_id]
            else:
                ok_chk, rec_chk, receipt = requirements.validate_check_payload(
                    self.task, args if isinstance(args, Mapping) else {}
                )
                if ok_chk and rec_chk is not None:
                    requirements.apply_check_record(self.task, rec_chk)
                    if self.task is not None:
                        self.session.task = self.task.to_dict()
                        self._save_session()
            self._finish_call(call_id, name, args, receipt)
            return
        if self._req_decision is not None and call_id in self._req_decision.blocked_call_ids:
            blocked = requirements.build_blocked_receipt(self._req_decision, name)
            self._finish_call(call_id, name, args, blocked)
            return
        # Stage 1: per-call necessity check BEFORE authorization card, directory card,
        # recovery blocking, deferred dispatch, or actual write.
        unnecessary = requirements.check_call_necessity(
            self.task,
            name,
            args if isinstance(args, Mapping) else {},
            check_record=(self._req_decision.checked_record if self._req_decision is not None else None),
        )
        if unnecessary is not None:
            self._notice(str(unnecessary.get("message") or f"已跳过非必需操作 {name}。"), "skipped_out_of_scope")
            self._finish_call(call_id, name, args, unnecessary)
            return
        # Stage 4: bounded verification protocol check BEFORE evaluating update_goal.
        if name == "update_goal" and self._turn is not None and self.task is not None:
            raw_items = args.get("updates") if isinstance(args.get("updates"), list) and args.get("updates") else (args.get("criteria") or ())
            target_ids = [
                str(item.get("id") or "").strip()
                for item in (raw_items if isinstance(raw_items, (list, tuple)) else ())
                if isinstance(item, Mapping) and str(item.get("id") or "").strip()
            ]
            scope = int(getattr(self.task, "scope_version", 1) or 1)
            goal_block = self._turn.recovery.check_goal_gap(self.task.id, scope, target_ids, args)
            if goal_block is not None:
                self.task.retry_state = self._turn.recovery.export_state()
                self.session.task = self.task.to_dict()
                self._finish_call(call_id, name, args, goal_block)
                return
        if (self._turn is not None
                and name not in requirements.INTERACTION_ONLY_TOOLS
                and name != "request_install_project"):
            rec_block = self._turn.recovery.before(call_id, name, args)
            if rec_block is not None:
                if self.task is not None:
                    self.task.retry_state = self._turn.recovery.export_state()
                    self.session.task = self.task.to_dict()
                self._finish_call(call_id, name, args, rec_block)
                return
        if name in _DEFERRED_TOOLS and getattr(self.runtime, "jobs", None) is not None:
            if name in requirements.EXPORT_EFFECT_TOOLS and hasattr(self.runtime, "check_export_precondition"):
                auth_decision = self.runtime.auth.decide(AuthorizationClass.EXPORT)
                if auth_decision.allowed:
                    pre_err = self.runtime.check_export_precondition(args, self.session_id)
                    if (isinstance(pre_err, Mapping)
                            and pre_err.get("reason") == "directory_not_selected"
                            and pre_err.get("recoverable_by_user") is True):
                        self._process_tool_result(call_id, name, args, pre_err)
                        return
            if self._begin_deferred_call(call_id, name, args):
                return
        result = self._execute_tool(name, args)
        self._process_tool_result(call_id, name, args, result)

    def _process_tool_result(self, call_id: str, name: str, args: Mapping[str, Any],
                             result: Mapping[str, Any]) -> None:
        result = dict(result) if isinstance(result, Mapping) else {}
        if not isinstance(result.get("ok"), bool):
            result["ok"] = not bool(result.get("error_code"))
        if (str(result.get("error_code") or "") == "not_authorized"
                and str(result.get("reason") or "") == "directory_not_selected"
                and result.get("recoverable_by_user") is True
                and result.get("executed") is False
                and name in requirements.EXPORT_EFFECT_TOOLS):
            self._open_precondition_card(
                call_id, name, args, result,
                approved_once=(self._approved_once_call_id == call_id),
            )
            return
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

    def _settle_one_call(
        self,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        duration: float = 0.0,
    ) -> Tuple[bool, Optional[Exception]]:
        """Settle a single tool call into turn history, session entries, and evidence.

        Separated from ``_continue_batch()`` so read batches can deliver a contiguous
        ready prefix in exact original order without recursing.
        """
        duration = duration or max(0.0, time.time() - self._last_call_started)
        turn = self._turn
        settlement_error: Optional[Exception] = None
        if turn is not None:
            try:
                turn.settle(call_id, name, args, dict(result), session=_TurnAdapter(self))
            except Exception as exc:
                settlement_error = exc
        session = self.session
        if name != requirements.INTERNAL_CHECK_TOOL_NAME:
            entry = tool_entry(
                name, args, dict(result),
                summary=self._tool_summary(name, result),
                time=time.time(), call_id=call_id, duration=duration, turn=self._turn_index,
            )
            self._record_entry(entry)
        if settlement_error is not None:
            return False, settlement_error
        if turn is not None:
            try:
                if self.task is not None:
                    self.task.retry_state = turn.recovery.export_state()
                    session.task = self.task.to_dict()
                session.messages = clean_history(list(turn.messages[1:]))
                session.tokens = self._turn_base_tokens + int(turn.tokens or 0)
                session.context_tokens = int(turn.used or 0)
            except Exception:
                pass
            self._save_session()
        if name not in ("ask_user", "present_plan", "update_goal", "propose_skill",
                        "request_install_project", requirements.INTERNAL_CHECK_TOOL_NAME):
            self._record_tool_result(name, args, result)
        self._maybe_plugin_card(name, args, result)
        return True, None

    def _finish_call(self, call_id: str, name: str, args: Mapping[str, Any],
                     result: Mapping[str, Any], *, duration: float = 0.0) -> None:
        ok, settlement_error = self._settle_one_call(call_id, name, args, result, duration=duration)
        if not ok:
            self._handle_error(settlement_error)
            return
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
        return goal_verification.digest_value(value)

    def _current_evidence(self, scope: Optional[int] = None) -> List[Dict[str, Any]]:
        return goal_verification.current_evidence(self.task, scope=scope)

    def _add_evidence(self, item: Dict[str, Any]) -> bool:
        return goal_verification.add_evidence(self.task, item)

    def _record_error(self, tool: str, details: Mapping[str, Any]) -> None:
        goal_verification.record_error(self.task, tool, details)

    def _receipt_facts(self, raw: Any) -> Dict[str, Any]:
        return goal_verification.receipt_facts(raw)

    @staticmethod
    def _receipt_refs(raw: Any, args: Any) -> List[str]:
        return goal_verification.receipt_refs(raw, args)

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
        # Record partial effects (e.g., WorkspaceReceipt ok=False with page_registered=True)
        # so confirmed side effects are never lost or re-executed.
        has_partial_effect = bool(
            result.get("page_registered") is True
            or result.get("view_opened") is True
            or result.get("focused") is True
            or result.get("partial") is True
        )
        if result.get("ok") or has_partial_effect:
            facts = self._receipt_facts(result)
            refs = self._receipt_refs(result, args)
            item: Dict[str, Any] = {
                "tool": str(name), "facts": facts, "refs": refs, "scope": scope,
            }
            if not result.get("ok") and has_partial_effect:
                item["partial"] = True
            summary = result.get("summary")
            if isinstance(summary, str) and summary.strip():
                item["summary"] = summary.strip()[:200]
            filename = result.get("filename")
            if isinstance(filename, str) and filename and result.get("ok") and name in ("export_1d", "export_map"):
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
            if result.get("ok") and name in ("write_project_file", "edit_project_file", "delete_project_file", "test_project",
                        "load_project", "reload_project") and isinstance(args, Mapping):
                if name == "edit_project_file" and result.get("replayed"):
                    self.session.task = task.to_dict()
                    return
                project_id = str(args.get("project_id") or "")
                if project_id:
                    summary_info = self.runtime.projects.summary(project_id)
                    digest = str(summary_info.get("digest") or summary_info.get("content_sha256") or summary_info.get("content_digest") or "")
                    if digest:
                        facts["project_digest"] = digest
                        if isinstance(task.usage, dict):
                            task.usage["project_digest"] = digest
                            task.usage["project_version"] = summary_info.get("version", "")
                    if name in ("write_project_file", "edit_project_file", "delete_project_file"):
                        path_value = args.get("path")
                        if isinstance(path_value, str) and path_value and path_value not in item["refs"]:
                            item["refs"].append(path_value)
            self._add_evidence(item)
            # Recovery succeeded: clear recovering phase so buoy transitions orange -> blue.
            if result.get("ok") and task.phase == PHASE_RECOVERING:
                set_phase(task, PHASE_NONE)
                self._pet()
            self.session.task = task.to_dict()
            if result.get("ok"):
                return
        code = str(result.get("error_code") or "")
        if code in _NO_RECORD_ERROR_CODES:
            return
        err: Dict[str, Any] = {"tool": str(name), "error_code": code[:64], "scope": scope}
        reason = result.get("reason") or result.get("field") or ""
        if reason:
            err["reason"] = str(reason)[:120]
        self._record_error(name, err)
        # Enter orange recovering phase when self-correcting a recoverable tool error.
        hard_stops = frozenset({
            "declined", "revoked", "cancelled", "decision_required",
            "requirements_check_required", "write_unknown", "request_conflict",
        })
        if code and code not in hard_stops and not result.get("requires_user"):
            set_phase(task, PHASE_RECOVERING)
            self._pet()
        self.session.task = task.to_dict()

    def _evidence_supported(self, evidence: Any, items: Sequence[Mapping[str, Any]]) -> bool:
        return goal_verification.evidence_supported(
            evidence,
            items,
            session_id=self.session_id,
            measure_store=getattr(self.runtime, "_measure_results", {}) or {},
            review_store=getattr(self.runtime, "_reviews", {}) or {},
            conflicts=getattr(self.runtime, "_unresolved_conflicts", {}) or {},
            page_revision=(self.runtime.page_revision if hasattr(self.runtime, "page_revision") else None),
        )

    def _goal_artifacts(self) -> List[Dict[str, str]]:
        return goal_verification.goal_artifacts(self.task, project_id=str(self.session.project_id or ""))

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
        assessment = self._assess_completion(verification=getattr(self, "last_verification", None))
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
            "deliverables": [d.to_dict() for d in assessment.deliverables],
            "pending_waits": list(assessment.pending_waits),
            "blocked_items": list(assessment.blocked_items),
            "unverified_items": list(assessment.unverified_items),
            "executable_gaps": list(assessment.executable_gaps),
            "next_action": assessment.next_action,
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
        scope = int(getattr(task, "scope_version", 1) or 1)
        outcome = goal_verification.evaluate_update_goal(
            task.criteria,
            args,
            self._current_evidence(),
            scope_version=scope,
            session_id=self.session_id,
            measure_store=getattr(self.runtime, "_measure_results", {}) or {},
            review_store=getattr(self.runtime, "_reviews", {}) or {},
            conflicts=getattr(self.runtime, "_unresolved_conflicts", {}) or {},
            page_revision=(self.runtime.page_revision if hasattr(self.runtime, "page_revision") else None),
        )
        if not outcome.get("ok"):
            affected = list(outcome.get("narrowing") or ())
            self._record_error("update_goal", {"error_code": outcome["error_code"],
                                               "criteria": affected[:8]})
            if self._turn is not None:
                gstat = self._turn.recovery.record_goal_outcome(
                    task.id, scope, affected, rejected=True, args=args,
                )
                task.retry_state = self._turn.recovery.export_state()
                if gstat.get("paused"):
                    task.stop_code = "verification_protocol_limit"
                    task.reason = "验收条件连续 3 次无效更新，已暂停自动纠错。"
                    task.next_action = "请补齐缺失证据或修改验收条件后再继续。"
                    self._notice(
                        "验收条件连续 3 次无进展，已暂停对该缺口的自动纠错。",
                        "verification_protocol_limit",
                    )
                self.session.task = task.to_dict()
            self._finish_goal_call(call_id, name, args, outcome["receipt"])
            return
        new_criteria = outcome["criteria"]
        rejected = outcome["rejected"]
        for rej in rejected:
            self._record_error("update_goal", {
                "error_code": "evidence_rejected",
                "criterion": rej["id"],
                "reason": rej.get("reason", ""),
                "missing": list(rej.get("missing") or ()),
            })
        if self._turn is not None:
            gstat = self._turn.recovery.record_goal_outcome(
                task.id,
                scope,
                [r["id"] for r in rejected],
                rejected=bool(rejected),
                progressed_ids=outcome.get("progressed_ids") or (),
                args=args if rejected else None,
            )
            task.retry_state = self._turn.recovery.export_state()
            if gstat.get("paused"):
                task.stop_code = "verification_protocol_limit"
                task.reason = "验收条件连续 3 次缺少可核验依据，已暂停自动纠错。"
                task.next_action = "请补齐缺失的引用或对象证据后再继续。"
                self._notice(
                    "验收条件连续 3 次缺少可核验依据，已暂停对该缺口的自动纠错。",
                    "verification_protocol_limit",
                )
        task.criteria = new_criteria
        host_status = outcome["host_status"]
        reason = outcome["reason"]
        task.reason = reason[:2000]
        # Passing criteria updates the goal card. Only closing the turn can
        # finish the task: the model may still ask a question or call tools.
        if host_status == "blocked":
            try:
                transition(task, BLOCKED, reason or "目标受阻")
            except Exception:
                pass
        self.session.task = task.to_dict()
        if rejected:
            details_txt = "；".join(
                f"{r['id']}:{r.get('reason', 'unsupported_evidence')}" for r in rejected[:4]
            )
            self._notice(f"部分验收条件缺少可核验依据，已保留为待处理（{details_txt}）。", "evidence_rejected")
        self._update_goal_card(host_status, new_criteria, reason, rejected)
        self._finish_goal_call(call_id, name, args, outcome["receipt"])

    def _evaluate_goal_reply_text(self, text: str, *, verification: Optional[Mapping[str, Any]] = None) -> None:
        task = self.task
        if task is None or not isinstance(task.criteria, list):
            return
        criteria, downgraded = goal_verification.evaluate_goal_reply_criteria(
            task.criteria,
            self._current_evidence(),
            verification=verification,
            session_id=self.session_id,
            measure_store=getattr(self.runtime, "_measure_results", {}) or {},
            review_store=getattr(self.runtime, "_reviews", {}) or {},
            conflicts=getattr(self.runtime, "_unresolved_conflicts", {}) or {},
            page_revision=(self.runtime.page_revision if hasattr(self.runtime, "page_revision") else None),
        )
        if not downgraded:
            return
        downgraded_ids = [item["id"] for item in downgraded]
        self._notice("部分验收条件缺少可核验依据，已保留为待处理：" + "、".join(downgraded_ids[:6]),
                     "evidence_rejected")
        self._record_error("update_goal", {"error_code": "evidence_rejected", "criteria": downgraded_ids[:8]})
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
            card = card_flow.build_question_card(call_id, questions)
            if self.task is not None:
                card.update(task_id=self.task.id, recipient_key=self.session.recipient_key)
            self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
            self._set_state("waiting_question")
            self._record_card(card)
            self._ensure_fallback_notice(
                f"question:{card['card_id']}",
                "需要你确认关键选择后才能继续执行。",
                "waiting_question",
                "请在提问卡中回答后继续。",
            )
            return
        if name == "present_plan":
            plan, card_payload = card_flow.build_plan_card(call_id, args, list(self.cards.values()))
            self.plan = plan
            self.plan_pending = True
            card = self._record_card(card_payload)
            self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
            self._set_state("waiting_plan")
            return
        if name == "update_goal":
            self._handle_update_goal(call_id, name, args)
            return
        if name == "propose_skill":
            card = self._record_card(card_flow.build_skill_card(args))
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

    def _open_precondition_card(
        self,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        approved_once: bool = False,
    ) -> None:
        task_id = str(self.task.id) if self.task is not None else ""
        scope = int(getattr(self.task, "scope_version", 1) or 1) if self.task is not None else 1
        card, hold = card_flow.build_precondition_card(
            call_id, name, args, result,
            task_id=task_id, scope_version=scope, approved_once=approved_once,
        )
        recorded = self._record_card(card)
        self._precondition_hold = hold
        self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": recorded["card_id"]}
        self._ensure_fallback_notice(
            f"precondition:{recorded['card_id']}",
            str(recorded.get("context") or "需要补齐执行条件后才能继续。"),
            "waiting_question",
            "请在卡片中选择目录或跳过本次操作。",
        )
        self._set_state("waiting_question")
        self._save_session()

    def resolve_precondition(self, card_id: str, action: str, *, path: Any = None) -> Dict[str, Any]:
        """Resolve an open precondition card (select directory / invalid retry / cancel / skip)."""
        hold = self._precondition_hold
        card = self.cards.get(card_id)
        norm = str(action or "").strip().lower()
        if norm in ("select", "choose", "apply", "选择"):
            config_valid = bool(self._turn is not None and self._active_config_matches_turn())
            if not config_valid:
                dec = card_flow.decide_precondition_action(hold, card, card_id, "select", config_valid=False)
                if dec.get("action") == "revoke":
                    self._precondition_hold = None
                    self._held_call = None
                    self._update_card(card_id, **dec["card_updates"])
                return dec["receipt"]
            # Check card/hold validity BEFORE mutating directory so duplicate clicks never mutate state.
            pre_check = card_flow.decide_precondition_action(hold, card, card_id, "select", config_valid=True, path_valid=None)
            if not pre_check.get("ok"):
                return pre_check["receipt"]
            dir_res = self.set_directory(path)
            if not dir_res.get("ok"):
                retry_dec = card_flow.decide_precondition_action(
                    hold, card, card_id, "select",
                    config_valid=True,
                    path_valid=False,
                    path_error=str(dir_res.get("message") or "所选目录无效或不可写，请重新选择。"),
                )
                self._update_card(card_id, **retry_dec["card_updates"])
                return retry_dec["receipt"]
            dec = card_flow.decide_precondition_action(hold, card, card_id, "select", config_valid=True, path_valid=True)
            if not dec.get("ok"):
                return dec["receipt"]
            resolved_hold = dec["hold"]
            # Mark resolved BEFORE executing so duplicate/re-entrant clicks can never run twice.
            self._precondition_hold = None
            self._held_call = None
            self._update_card(card_id, **dec["card_updates"])
            self._set_state("running")
            previous = self.runtime.confirm_callback
            if resolved_hold.get("approved_once"):
                self.runtime.confirm_callback = lambda _prompt: True
            try:
                result = self._execute_tool(resolved_hold["name"], resolved_hold["args"])
            finally:
                self.runtime.confirm_callback = previous
            result = dict(result)
            self._process_tool_result(resolved_hold["call_id"], resolved_hold["name"], resolved_hold["args"], result)
            return result
        dec = card_flow.decide_precondition_action(hold, card, card_id, action)
        if not dec.get("ok"):
            return dec["receipt"]
        resolved_hold = dec["hold"]
        self._precondition_hold = None
        self._held_call = None
        self._mark_cancelled_precondition_deliverable(resolved_hold)
        self._update_card(card_id, **dec["card_updates"])
        if dec.get("notice"):
            self._notice(*dec["notice"])
        self._set_state("running")
        self._finish_call(resolved_hold["call_id"], resolved_hold["name"], resolved_hold["args"], dec["receipt"])
        return dict(dec["receipt"])

    def _mark_cancelled_precondition_deliverable(self, hold: Mapping[str, Any]) -> None:
        """Persist user cancellation on matching active export deliverable(s)."""
        task = self.task
        if task is None or str(hold.get("precondition") or "") != "export_directory":
            return
        args = hold.get("args") if isinstance(hold.get("args"), Mapping) else {}
        fname = str(args.get("filename") or "").strip().lower()
        target_id = str(args.get("page_id") or "").strip().lower()

        def _cancel_in(items: Any) -> bool:
            if not isinstance(items, list):
                return False
            changed = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("cancelled") is True or str(item.get("status") or "").strip().lower() == "cancelled":
                    continue
                if not requirements.deliverable_authorizes_effect(item, "export", args):
                    continue
                d_target = str(item.get("target") or "").strip().lower()
                if d_target:
                    matched = False
                    if fname and (d_target == fname or d_target.endswith("/" + fname) or d_target.endswith("\\" + fname)):
                        matched = True
                    elif target_id and d_target == target_id:
                        matched = True
                    if not matched:
                        continue
                item["cancelled"] = True
                item["status"] = "cancelled"
                changed = True
            return changed

        changed = _cancel_in(task.deliverables)
        req_check = task.usage.get("requirement_check") if isinstance(task.usage, dict) else None
        if isinstance(req_check, dict):
            changed = _cancel_in(req_check.get("deliverables")) or changed
        if changed:
            self.session.task = task.to_dict()

    # ------------------------------------------------------------------ 权限卡
    def _open_permission_card(self, call_id: str, name: str, args: Mapping[str, Any],
                              result: Mapping[str, Any]) -> None:
        card = self._record_card(card_flow.build_permission_card(call_id, name, args, result))
        self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
        self._ensure_fallback_notice(
            f"permission:{card['card_id']}",
            f"操作「{name}」需要你的授权确认。",
            "waiting_permission",
            "请在确认卡中选择允许或拒绝。",
        )
        self._set_state("waiting_permission")

    def approve_permission(self, card_id: str) -> Dict[str, Any]:
        decision = card_flow.decide_approve_permission(
            self.cards.get(card_id),
            self._held_call,
            card_id,
            config_valid=bool(self._turn is not None and self._active_config_matches_turn()),
        )
        if not decision.get("ok"):
            if decision.get("action") == "revoke":
                self._held_call = None
                self._update_card(card_id, **decision["card_updates"])
            return decision["receipt"]
        held = decision["held"]
        previous = self.runtime.confirm_callback
        self.runtime.confirm_callback = lambda _prompt: True
        self._approved_once_call_id = str(held.get("call_id") or "")
        try:
            result = self._execute_tool(held["name"], held["args"])
        finally:
            self.runtime.confirm_callback = previous
        result = dict(result)
        self._update_card(card_id, **decision["card_updates"])
        self._record_entry({
            "kind": "approval", "name": held["name"], "args": _safe_json(held["args"]),
            "approved": True, "actor": "agent", "time": time.time(), "turn": self._turn_index,
        })
        self._set_state(decision["state"])
        if (str(result.get("error_code") or "") == "not_authorized"
                and str(result.get("reason") or "") == "directory_not_selected"
                and result.get("recoverable_by_user") is True
                and result.get("executed") is False
                and held["name"] in requirements.EXPORT_EFFECT_TOOLS):
            self._open_precondition_card(
                held["call_id"], held["name"], held["args"], result, approved_once=True,
            )
            self._approved_once_call_id = ""
            return result
        self._approved_once_call_id = ""
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    def decline_permission(self, card_id: str) -> Dict[str, Any]:
        decision = card_flow.decide_decline_permission(self.cards.get(card_id), self._held_call, card_id)
        if not decision.get("ok"):
            return decision["receipt"]
        held = decision["held"]
        result = decision["receipt"]
        self._update_card(card_id, **decision["card_updates"])
        self._record_entry({
            "kind": "approval", "name": held["name"], "args": _safe_json(held["args"]),
            "approved": False, "actor": "agent", "time": time.time(), "turn": self._turn_index,
        })
        self._set_state(decision["state"])
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    # ------------------------------------------------------------------ 提问卡
    def answer_question(self, card_id: str, answers: Mapping[str, Any]) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        decision = card_flow.decide_answer_question(
            card,
            self._held_call,
            card_id,
            answers,
            supplement=str(self._question_supplement.get(card_id, "") or ""),
        )
        if not decision.get("ok"):
            return decision["receipt"]
        if self.task is not None:
            receipt = decision["receipt"]
            for question in receipt["questions"]:
                labels = {o.get("id"): o.get("label") for o in question.get("options", [])}
                values = receipt["answers"].get(question.get("id"), [])
                answer = "、".join(str(labels.get(v) or v) for v in values)
                self.task.decisions.append(f"{question.get('prompt', '')} {answer}"[:1000])
            if receipt.get("supplement"):
                self.task.decisions.append(str(receipt["supplement"])[:1000])
            self.task.open_questions = []
            prev_scope = int((self.task.usage or {}).get("scope_version", getattr(self.task, "scope_version", 1)) or 1)
            new_scope = bump_scope_version(self.task)
            # Answering a user question advances scope_version while preserving
            # still-applicable evidence items from the prior scope (unless stale/conflicted).
            for ev in list(self.task.evidence or ()):
                if not isinstance(ev, dict) or int(ev.get("scope", 0) or 0) != prev_scope:
                    continue
                if ev.get("stale") or ev.get("invalidated"):
                    continue
                carried = dict(ev)
                carried["scope"] = new_scope
                carried["carried_from_scope"] = prev_scope
                self._add_evidence(carried)
            self.session.task = self.task.to_dict()
        self._question_supplement.pop(card_id, None)
        held = decision["held"]
        result = decision["receipt"]
        if held.get("restored"):
            return {**result, **self._resume_after_question(card_id, decision["card_updates"])}
        self._update_card(card_id, **decision["card_updates"])
        self._set_state(decision["state"])
        self._finish_call(held["call_id"], held["name"], held["args"], result)
        return result

    def decline_question(self, card_id: str) -> Dict[str, Any]:
        decision = card_flow.decide_decline_question(self.cards.get(card_id), self._held_call, card_id)
        if not decision.get("ok"):
            return decision["receipt"]
        held = decision["held"]
        if held.get("restored"):
            self.task.decisions.append("用户取消了上次的提问，未确认任何选项。")
            self.task.open_questions = []
            return {**decision["return_value"], **self._resume_after_question(card_id, decision["card_updates"])}
        self._update_card(card_id, **decision["card_updates"])
        self._set_state(decision["state"])
        self._finish_call(held["call_id"], held["name"], held["args"], decision["receipt"])
        return dict(decision["return_value"])

    def _resume_after_question(self, card_id: str, updates: Mapping[str, Any]) -> Dict[str, Any]:
        # Persist the decision even if the service is unavailable or the user
        # needs to review a handoff or a changed project before continuing.
        self._held_call = None
        transition(self.task, PAUSED, "等待核对恢复条件")
        self.session.task = self.task.to_dict()
        self._set_state("idle")
        self._update_card(card_id, **updates)
        return self.restore_continue()

    # ------------------------------------------------------------------ 计划卡
    def plan_action(self, card_id: str, version: int, action: str,
                    edits: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        card = self.cards.get(card_id)
        decision = card_flow.decide_plan_action(card, self._held_call, card_id, version, action, edits=edits)
        if not decision.get("ok"):
            return decision["receipt"]
        act = decision["action"]
        if act == "request_revise":
            card["revise_requested"] = True
            self._notice(*decision["notice"])
            return decision["receipt"]
        if act == "edit":
            plan = decision["plan"]
            card["plan"] = plan
            if self.plan is not None:
                self.plan.update(plan)
            self._update_card(card_id, **decision["card_updates"])
            return decision["receipt"]
        held = decision["held"]
        if act == "exit":
            self.plan_pending = False
            self.builtin = None
            if self.task is not None:
                self.task.builtin = None
            self._update_card(card_id, **decision["card_updates"])
            self.stop()
            self._notice(*decision["notice"])
            return decision["receipt"]
        if act == "approve":
            if decision.get("switch_to_goal"):
                self.set_builtin("goal")
                self.task.builtin = "goal"
                self.task.goal = str((card.get("plan") or {}).get("goal") or self.task.goal)
            self.plan_pending = False
            self._update_card(card_id, **decision["card_updates"])
            self._set_state(decision["state"])
            self._finish_call(held["call_id"], held["name"], held["args"], decision["receipt"])
            return decision["receipt"]
        if act == "reject":
            self.plan_pending = False
            self._update_card(card_id, **decision["card_updates"])
            self._set_state(decision["state"])
            self._finish_call(held["call_id"], held["name"], held["args"], decision["receipt"])
            return decision["receipt"]
        return failure("invalid_arguments", field="action", message="未知计划动作。")

    # ------------------------------------------------------------------ 插件卡 / Skill 卡
    def _restore_project_cards(self, session: Session) -> None:
        # 恢复工程卡。问题单独按任务归属恢复，旧许可不能复用。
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
        return card_flow.plugin_install_info(card)

    def pending_install_card(self) -> Optional[Dict[str, Any]]:
        """返回最适合展示在输入框上方常驻操作条的插件卡（没有则返回 None）。"""
        return card_flow.select_pending_install_card(self.cards, self._card_order)

    @property
    def plugin_actions_locked(self) -> bool:
        """A quiet stream is not a finished authoring turn."""
        if (self._closed or self._held_call is not None
                or self.state in ("waiting_question", "waiting_permission", "waiting_plan")):
            return True
        unfinished = self.task is not None and self.task.state not in _FINAL_TASK_STATES
        if self.session.work_mode != "authoring" and not (unfinished and self.task.work_mode == "authoring"):
            return False
        return (self.state not in ("idle", "done", "stopped")
                or self._turn is not None or self.paused or self._restorable_pending or unfinished)

    def dismiss_plugin_install(self, card_id: str) -> Optional[Dict[str, Any]]:
        updates = card_flow.dismiss_plugin_install_updates(self.cards.get(card_id))
        if updates is None:
            return None
        return self._update_card(card_id, **updates)

    def _handle_request_install_project(self, call_id: str, name: str, args: Mapping[str, Any]) -> None:
        project_id = str((args or {}).get("project_id") or "").strip()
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
        versions = self.runtime.installed_project_versions([project_id])
        installed_version = str(versions.get(project_id, "") or "").strip()
        trial_loaded = bool(self.runtime.auth.gate_for(project_id).loaded)
        existing = next(
            (card for card in self.cards.values()
             if card.get("kind") == "plugin" and card.get("project_id") == project_id),
            None,
        )
        report = getattr(self.runtime.projects, "reports", {}).get(project_id)
        decision = card_flow.evaluate_install_project_request(
            args,
            summary=summary,
            installed_version=installed_version,
            trial_loaded=trial_loaded,
            existing_card=existing,
            report=report,
            name=name,
        )
        if not decision.get("ok") or decision.get("action") == "already_installed":
            self._finish_call(call_id, name, args, decision["receipt"])
            return
        payload = decision["payload"]
        if existing:
            card = self._update_card(existing["card_id"], reanchor=True, **payload)
        else:
            card = self._record_card({"kind": "plugin", "card_id": _card_id("plugin"), **payload}, reanchor=True)
        if decision.get("pause_after_batch"):
            self._pause_after_batch = True
        receipt = dict(decision["receipt_base"])
        receipt["card_id"] = card["card_id"] if card else ""
        self._finish_call(call_id, name, args, receipt)

    def record_project_result(self, card_id: str, *, installed_version: str = "") -> None:
        """界面完成安装或结束试用后更新卡片，不暴露安装工具。"""
        card = self.cards.get(card_id)
        if not card or card.get("kind") != "plugin":
            return
        pid = card["project_id"]
        updates = card_flow.project_result_updates(
            card,
            trial_loaded=self.runtime.auth.gate_for(pid).loaded,
            installed_version=installed_version,
        )
        if updates is not None:
            self._update_card(card_id, **updates)

    def _maybe_plugin_card(self, name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if name not in card_flow.PLUGIN_CARD_TRIGGER_TOOLS:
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
        if not str(getattr(self.session, "project_id", "") or "").strip():
            self.set_project(project_id)

    def plugin_action(self, card_id: str, action: str) -> Dict[str, Any]:
        if self.plugin_actions_locked:
            return failure("busy", message="插件制作任务尚未结束，请稍后再操作。")
        decision = card_flow.decide_plugin_action(self.cards.get(card_id), action)
        if not decision.get("ok"):
            return decision["receipt"]
        tool_name = decision["tool_name"]
        args = decision["args"]
        result = dict(self._execute_tool(tool_name, args))
        self._record_entry(tool_entry(tool_name, args, result, summary=self._tool_summary(tool_name, result),
                                      time=time.time(), turn=self._turn_index))
        self._maybe_plugin_card(tool_name, args, result)
        return result

    def skill_action(self, card_id: str, action: str, **edits: Any) -> Dict[str, Any]:
        decision = card_flow.decide_skill_action(self.cards.get(card_id), action, edits)
        if not decision.get("ok"):
            return decision["receipt"]
        if decision["action"] == "cancel":
            self._update_card(card_id, **decision["card_updates"])
            return decision["receipt"]
        store = self.skill_store
        if store is None:
            try:
                store = SkillStore()
            except Exception:
                return failure("input_unavailable", message="Skill 存储不可用。")
        name = decision["name"]
        summary = decision["summary"]
        body = decision["body"]
        try:
            if decision["action"] == "replace":
                saved = store.save(name, summary, body, skill_id=decision["skill_id"], replace=True)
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
            if entry.get("task_id") and entry["task_id"] != task.id:
                continue
            if entry.get("recipient_key") != session.recipient_key:
                if entry.get("recipient_key") or session.recipient_contexts:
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
            try:
                current = self.runtime.execute_tool("describe_page", {"page_id": pid},
                                                    session_id=self.session_id, record_call=False)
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
                summary = self.runtime.projects.summary(project_id) or {}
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
        precond = self._precondition_hold
        if isinstance(precond, dict) and precond.get("status") == "open":
            card_id = str(precond.get("card_id") or "")
            return _BoolDict(ok=True, handled="precondition_pending", card_id=card_id,
                             task_id=(self.task.id if self.task else ""), state=self.state)
        if self.restored_question:
            return _BoolDict(ok=False, error_code="waiting_question", message="请先回答提问卡，或取消本次询问。")
        self._ambiguous_pending = None
        if not self._restorable_pending:
            if self.task is not None and self.task.state in (PAUSED, BLOCKED):
                if self.task.state == PAUSED and self.paused:
                    self.resume()
                    return _BoolDict(ok=True, resumed=True, state=self.state)
                self._restorable_pending = True
            else:
                return _BoolDict(ok=False, error_code="not_restorable")
        task = self.task
        if task is None:
            return _BoolDict(ok=False, error_code="not_restorable")
        try:
            settings = self.config.settings()
        except Rejected as exc:
            self._record_notice("请先检查模型服务配置。", code=str(exc.code))
            return _BoolDict(ok=False, error_code=str(exc.code))
        if self._switch_needed(self._recipient_key_for(settings)):
            return self._handoff_required()
        self._reset_runtime_only_keep_task()
        self._restore_project_cards(self.session)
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
        try:
            settings = self.config.settings()
        except Rejected as exc:
            self._record_notice("请先检查模型服务配置。", code=str(exc.code))
            return _BoolDict(ok=False, error_code=str(exc.code))
        if self._switch_needed(self._recipient_key_for(settings)):
            return self._handoff_required()
        if not self._effective_capabilities(settings).tool_calling:
            self._record_notice("当前模型未启用工具调用，无法恢复未完成任务。", code="tools_unavailable")
            return _BoolDict(ok=False, error_code="tools_unavailable")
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
        self._turn_index += 1
        self.session.recipient_key = self._recipient_key_for(settings)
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
        if self.restored_question:
            self._update_card(self._held_call["card_id"], status="cancelled", resolved=time.time())
            self._held_call = None
            self._set_state("idle")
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
        card, hold = card_flow.build_conflict_card(call_id, name, args, result)
        recorded = self._record_card(card)
        hold["card"] = dict(recorded)
        self._conflict_hold = hold
        card_id = hold["card_id"]
        self._held_call = {"call_id": call_id, "name": name, "args": dict(args or {}), "card_id": card_id}
        self._set_state("waiting_question")

    def _conflict_option_from_text(self, text: Any, action: Any) -> str:
        return card_flow.conflict_option_from_text(text, action)

    def resolve_conflict(self, card_id: str, option: Any, *, text: str = "") -> _BoolDict:
        rec = self._conflict_hold
        decision = card_flow.decide_conflict_resolution(rec, card_id, option, text=text)
        if not decision.get("ok"):
            if "notice" in decision:
                self._notice(*decision["notice"])
            payload = {"ok": False, "error_code": decision.get("error_code", "not_found")}
            if "message" in decision:
                payload["message"] = decision["message"]
            return _BoolDict(**payload)
        self._update_card(card_id, **decision["card_updates"])
        rec["status"] = "resolved"
        self._conflict_hold = None
        self._held_call = None
        call = decision["call"]
        choice = decision["choice"]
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
        receipt = decision["receipt"]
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
            try:
                if name == "search_project_files":
                    outcome = self.runtime.execute_tool(
                        name, snapshot_args, session_id=session_id, cancel_token=token,
                        record_call=False, call_id=call_id, task_id=task_id, **options
                    )
                else:
                    outcome = self.runtime.execute_tool(
                        name, snapshot_args, session_id=session_id,
                        record_call=False, call_id=call_id, task_id=task_id, **options
                    )
            except Rejected as exc:
                outcome = exc.receipt()
            except Exception as exc:  # noqa: BLE001
                outcome = failure("action_failed", message=str(exc)[:300], executed=False)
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
            try:
                handle.clear_payload()
            except Exception:
                pass
            # Re-verify source/page authorization on late background delivery.
            checker_src = getattr(self.runtime, "_check_tool_sources", None)
            if result.get("ok") and callable(checker_src):
                try:
                    rec_task_id = str(self.task.id) if self.task is not None else ""
                    checker_src(
                        self.session,
                        str(rec.get("name") or ""),
                        dict(rec.get("args") or {}),
                        caller="agent",
                        task_id=rec_task_id,
                    )
                except Rejected as exc:
                    result = exc.receipt()
            if rec.get("name") == "search_project_files" and result.get("ok"):
                checker = getattr(self.runtime, "check_project_boundary", None)
                if callable(checker):
                    blocked = checker(self.session_id, str(rec.get("name") or ""), dict(rec.get("args") or {}))
                    if blocked is not None:
                        result = dict(blocked)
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

    # ------------------------------------------------------------------ 同批只读并行 (read_batch)
    def _on_read_batch_event(self, payload: Mapping[str, Any]) -> None:
        job_id = str(payload.get("job_id") or "")
        state = str(payload.get("state") or "")
        progress = float(payload.get("progress", 0.0) or 0.0)
        note = str(payload.get("note") or "")
        if job_id and self.task is not None and isinstance(self.task.background, dict):
            entry = self.task.background.get(job_id)
            if entry is None:
                entry = {
                    "task_id": job_id, "state": state, "progress": progress,
                    "note": note, "phase": "read_batch", "tool": str(payload.get("tool") or ""),
                    "status": {"task_id": job_id, "state": state, "progress": progress, "note": note},
                }
                self.task.background[job_id] = entry
                self._emit("background", dict(payload))
                return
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
            if not changed:
                return
        self._emit("background", dict(payload))

    def _read_batch_binding_valid(self, batch: read_batch.ReadBatch) -> Tuple[bool, str]:
        if self._closed or self._cancelled:
            return False, "cancelled"
        if self._turn is not None and not self._active_config_matches_turn():
            return False, "revoked"
        if int(getattr(self.runtime, "auth_generation", 0)) != int(batch.binding.get("auth_generation", 0)):
            return False, "revoked"
        bg_fn = getattr(self.runtime, "binding_generation", None)
        if callable(bg_fn) and int(bg_fn(self.session_id)) != int(batch.binding.get("binding_generation", 0)):
            return False, "stale_target"
        if batch.category == "read_project_file":
            if str(self.session.work_mode or "") != "authoring":
                return False, "revoked"
            if str(self.session.project_id or "") != str(batch.binding.get("project_id") or ""):
                return False, "stale_target"
        return True, ""

    def _try_start_read_batch(self) -> bool:
        if self._closed or self._cancelled or self._read_batch is not None:
            return False
        jobs = getattr(self.runtime, "jobs", None)
        if jobs is None:
            return False
        category = read_batch.classify_homogeneous_category(self._pending_batch)
        if category is None:
            return False
        get_conc = getattr(self.runtime, "get_read_batch_concurrency", None)
        conc_map = get_conc() if callable(get_conc) else read_batch.DEFAULT_CONCURRENCY
        configured = read_batch.normalize_concurrency((conc_map or {}).get(category, 1))
        if configured <= 1:
            return False
        turn = self._turn
        if turn is None or not self._active_config_matches_turn():
            return False
        caps = getattr(turn, "capabilities", None)
        if caps is not None and not caps.tool_calling:
            return False
        session = self.session
        catalog = self.runtime.catalog()
        # Side-effect-free validation of EVERY item before taking snapshots or submitting jobs.
        for call_id, name, args in self._pending_batch:
            if name not in turn.tools:
                return False
            if self.plan_pending and name not in _READ_ONLY_DURING_PLAN:
                return False
            if intent_module.cancelled_step_for_tool(self._cancelled_steps, name, args):
                return False
            if turn.admission_result(call_id) is not None:
                return False
            if getattr(turn, "recovery", None) is not None and turn.recovery._dependency_overlap(name, args):
                return False
            plan = tool_dispatch.preflight_read_only(
                catalog,
                name,
                args,
                caller="agent",
                check_boundary=lambda n, a: self.runtime._check_project_boundary(session, n, a, caller="agent"),
                check_sources=lambda n, a: self.runtime._check_tool_sources(session, n, a),
                auth_decide=self.runtime.auth.decide,
                auth_level_value=self.runtime.auth.level_value,
                conflict_check=lambda n, a: self.runtime.conflict_block(session.id, n, a),
            )
            if plan.status != "execute" or plan.contribution is not None:
                return False

        auth_gen = int(getattr(self.runtime, "auth_generation", 0))
        bind_gen_fn = getattr(self.runtime, "binding_generation", None)
        bind_gen = int(bind_gen_fn(self.session_id)) if callable(bind_gen_fn) else 0
        task_id = str(self.task.id) if self.task is not None else self.session_id
        max_mem = int(getattr(jobs, "max_memory_bytes", 0) or 0)
        max_in_flight = configured

        shared_bytes = 0
        shared_payload: Any = None
        binding: Dict[str, Any] = {
            "auth_generation": auth_gen,
            "binding_generation": bind_gen,
            "config_identity": self._active_config_identity(),
        }
        items: List[read_batch.ReadBatchItem] = []

        if category == "measure":
            first_args = dict(self._pending_batch[0][2])
            try:
                prepared_view = operations.prepare_numeric_view(self.runtime, session, first_args)
            except Exception:
                return False
            # Verify all remaining items resolve to the exact same target/revision/generation.
            for _cid, _name, args in self._pending_batch[1:]:
                try:
                    _page, sid, pid, rev = operations._target(self.runtime, session, args)
                    operations._check_revision(args.get("revision"), rev)
                except Exception:
                    return False
                if (str(sid) != prepared_view.source_id
                        or str(pid) != prepared_view.page_id
                        or str(rev) != prepared_view.revision):
                    return False
            shared_bytes = int(prepared_view.shared_bytes)
            shared_payload = prepared_view
            binding.update({
                "source_id": prepared_view.source_id,
                "page_id": prepared_view.page_id,
                "revision": prepared_view.revision,
                "data_generation": prepared_view.data_generation,
            })
            est_list = [
                operations.estimate_measurement_temp_bytes(prepared_view, args)
                for _cid, _name, args in self._pending_batch
            ]
            max_temp = max(est_list) if est_list else 64 * 1024
            if max_mem > 0 and shared_bytes + (2 * max_temp) > max_mem:
                max_in_flight = 1
            for idx, (call_id, name, args) in enumerate(self._pending_batch):
                items.append(read_batch.ReadBatchItem(
                    index=idx,
                    call_id=call_id,
                    name=name,
                    args=dict(args),
                    estimate_bytes=est_list[idx],
                ))
            timeout = float(_DEFERRED_TIMEOUTS.get("measure", 180.0) or 180.0)
        else:
            project_id = str(self._pending_batch[0][2].get("project_id") or "").strip()
            if str(session.work_mode or "") != "authoring" or str(session.project_id or "") != project_id:
                return False
            if not self.runtime.projects.exists(project_id):
                return False
            for _cid, _name, args in self._pending_batch:
                if self.runtime.projects.validate_read_range(args.get("start_line"), args.get("end_line")) is not None:
                    return False
            shared_payload = read_batch.ProjectReadBatchState(project_id=project_id)
            binding.update({"project_id": project_id})
            # Conservative estimate per read item (strict text limit is 2 MiB).
            per_item_est = 256 * 1024
            if max_mem > 0 and (2 * per_item_est) > max_mem:
                max_in_flight = 1
            for idx, (call_id, name, args) in enumerate(self._pending_batch):
                items.append(read_batch.ReadBatchItem(
                    index=idx,
                    call_id=call_id,
                    name=name,
                    args=dict(args),
                    estimate_bytes=per_item_est,
                ))
            timeout = float(_DEFERRED_TIMEOUTS.get("read_project_file", 30.0) or 30.0)

        self._batch_seq += 1
        batch_id = f"{self.session_id}:{task_id}:{self._turn_index}:{self._request_epoch}:{self._batch_seq}"
        batch = read_batch.ReadBatch(
            batch_id=batch_id,
            category=category,
            session_id=self.session_id,
            task_id=task_id,
            turn_index=self._turn_index,
            request_epoch=self._request_epoch,
            caller_id="agent",
            items=items,
            max_in_flight=max_in_flight,
            binding=binding,
            shared_bytes=shared_bytes,
            shared_payload=shared_payload,
            timeout=timeout,
        )
        self._pending_batch = []
        self._read_batch = batch
        self._read_batch_verify_job = None
        if self.task is not None:
            if not isinstance(self.task.background, dict):
                self.task.background = {}
            try:
                transition(self.task, WAITING_BACKGROUND, "等待后台只读批处理")
            except Exception:
                pass
            self.session.task = self.task.to_dict()
        self._save_session()
        self._set_state("waiting_background")
        batch.submit_available(
            jobs,
            lambda it: self._make_read_batch_worker(batch, it),
            on_event=self._on_read_batch_event,
        )
        return True

    def _make_read_batch_worker(
        self,
        batch: read_batch.ReadBatch,
        item: read_batch.ReadBatchItem,
    ) -> Any:
        if batch.category == "measure":
            prepared = batch.shared_payload
            args_copy = dict(item.args)

            def _measure_worker(token: Any, progress: Any) -> Dict[str, Any]:
                try:
                    return operations.compute_numeric_measurement(
                        prepared, args_copy, cancel_token=token, progress=progress
                    )
                except Rejected as exc:
                    return {"_rejected_receipt": exc.receipt()}

            return _measure_worker

        state: read_batch.ProjectReadBatchState = batch.shared_payload
        projects_svc = self.runtime.projects
        args_copy = dict(item.args)
        project_id = state.project_id
        rel_path = str(args_copy.get("path") or "")
        norm_key = rel_path.replace("\\", "/").lstrip("/")
        start_line = args_copy.get("start_line")
        end_line = args_copy.get("end_line")
        ranged = start_line is not None or end_line is not None

        def _project_read_worker(token: Any, progress: Any) -> Dict[str, Any]:
            if token is not None and callable(getattr(token, "raise_if_cancelled", None)):
                token.raise_if_cancelled()
            progress(0.1, "读取工程摘要")
            with state.lock:
                if not state.init_done:
                    try:
                        ver, dig = projects_svc.scan_project_digest(project_id)
                        state.initial_version = ver
                        state.initial_digest = dig
                    except Exception as exc:
                        code = str(getattr(exc, "code", "") or "not_found")
                        msg = str(getattr(exc, "message", exc))[:300]
                        state.init_error = failure(code, message=msg, executed=False)
                    state.init_done = True
                init_error = dict(state.init_error) if state.init_error is not None else None
                init_ver = state.initial_version
                init_dig = state.initial_digest
            if init_error is not None:
                return {"_receipt": init_error}

            if token is not None and callable(getattr(token, "raise_if_cancelled", None)):
                token.raise_if_cancelled()
            progress(0.35, "读取 " + rel_path)
            is_owner = False
            with state.lock:
                cached = state.file_cache.get(norm_key)
                cached_err = state.file_errors.get(norm_key)
                ev = state.file_events.get(norm_key)
                if cached is None and cached_err is None and ev is None:
                    ev = threading.Event()
                    state.file_events[norm_key] = ev
                    is_owner = True
            if is_owner:
                try:
                    rel, raw, digest = projects_svc.read_file_raw_checked(
                        project_id, rel_path, ranged=ranged
                    )
                    with state.lock:
                        state.file_cache[norm_key] = (rel, raw, digest)
                except Exception as exc:
                    code = str(getattr(exc, "code", "") or "not_found")
                    msg = str(getattr(exc, "message", exc))[:300]
                    details = dict(getattr(exc, "details", {}) or {})
                    err_receipt = failure(code, message=msg, executed=False, **details)
                    with state.lock:
                        state.file_errors[norm_key] = err_receipt
                finally:
                    ev.set()
            elif cached is None and cached_err is None and ev is not None:
                ev.wait(timeout=15.0)

            with state.lock:
                cached = state.file_cache.get(norm_key)
                cached_err = state.file_errors.get(norm_key)
            if cached_err is not None:
                return {"_receipt": dict(cached_err)}
            if cached is None:
                return {"_receipt": failure("operation_failed", message="文件读取未完成。", executed=False)}
            rel, raw, digest = cached
            from bandscope.kernel import projects as k_projects
            if ranged and len(raw) > k_projects.MAX_TEXT_FILE_BYTES:
                return {
                    "_receipt": failure(
                        "limit",
                        message=f"文件 {rel} 大小超过文本上限（{k_projects.MAX_TEXT_FILE_BYTES} 字节）。",
                        executed=False,
                    )
                }
            receipt = projects_svc.format_read_receipt(
                project_id,
                rel,
                raw,
                digest,
                project_digest=init_dig,
                version=init_ver,
                requested_path=rel_path,
                start_line=start_line,
                end_line=end_line,
            )
            progress(1.0, "完成")
            return {"_receipt": receipt, "_initial_digest": init_dig}

        return _project_read_worker

    def _ensure_project_verify_job(self, batch: read_batch.ReadBatch, jobs: Any) -> bool:
        """Verify project digest in a background job once per delivery wave.

        Returns True when the wave's verification result is ready to consume.
        """
        state = batch.shared_payload
        if not isinstance(state, read_batch.ProjectReadBatchState):
            return True
        if state.init_error is not None:
            return True
        if state.verified_wave == batch.delivery_wave and state.verified_status:
            return True
        verify_job = self._read_batch_verify_job
        if verify_job is not None:
            if not verify_job.done():
                return False
            st = str(getattr(verify_job, "state", "") or "")
            raw = verify_job.result if st == "succeeded" else None
            try:
                verify_job.clear_payload()
            except Exception:
                pass
            self._read_batch_verify_job = None
            state.verified_wave = batch.delivery_wave
            if isinstance(raw, Mapping):
                state.verified_status = str(raw.get("status") or "error")
                state.verified_digest = str(raw.get("digest") or "")
                state.verified_error = raw.get("error")
            else:
                state.verified_status = "error"
                state.verified_error = failure("content_changed", message="工程摘要复核失败。", executed=False)
            return True

        projects_svc = self.runtime.projects
        pid = state.project_id
        expected = state.initial_digest

        def _verify_worker(token: Any, progress: Any) -> Dict[str, Any]:
            try:
                _ver, current_digest = projects_svc.scan_project_digest(pid)
            except Exception as exc:
                code = str(getattr(exc, "code", "") or "not_found")
                msg = str(getattr(exc, "message", exc))[:300]
                return {"status": "not_found", "digest": "", "error": failure(code, message=msg, executed=False)}
            if expected and current_digest != expected:
                return {
                    "status": "content_changed",
                    "digest": current_digest,
                    "error": failure(
                        "content_changed",
                        reason="project_changed",
                        message="工程在读取期间发生变更，已丢弃未交付结果。",
                        executed=False,
                    ),
                }
            return {"status": "ok", "digest": current_digest, "error": None}

        try:
            self._read_batch_verify_job = jobs.submit(
                _verify_worker,
                kind="agent-verify-project",
                heavy=False,
                estimate_bytes=0,
                timeout=15.0,
                session_id=self.session_id,
                task_id=batch.task_id,
                batch_id=batch.batch_id,
                caller_id=batch.caller_id,
            )
            return False
        except Exception:
            state.verified_wave = batch.delivery_wave
            state.verified_status = "error"
            state.verified_error = failure("content_changed", message="无法提交工程摘要复核任务。", executed=False)
            return True

    def _pump_read_batch(self) -> None:
        batch = self._read_batch
        if batch is None:
            return
        jobs = getattr(self.runtime, "jobs", None)
        if jobs is None:
            self._invalidate_read_batch("input_unavailable", settle=True)
            return
        batch.poll(jobs, on_event=self._on_read_batch_event)
        if self.paused:
            return
        valid, invalid_code = self._read_batch_binding_valid(batch)
        if not valid:
            self._invalidate_read_batch(invalid_code, settle=True)
            return
        prefix = batch.ready_prefix()
        if prefix and batch.category == "read_project_file":
            has_ok_ready = any(
                it.state == read_batch.ITEM_READY
                and isinstance(it.outcome, Mapping)
                and isinstance(it.outcome.get("_receipt"), Mapping)
                and bool(it.outcome["_receipt"].get("ok"))
                for it in prefix
            )
            if has_ok_ready and not self._ensure_project_verify_job(batch, jobs):
                return
        if prefix:
            stop_reason = ""
            for item in prefix:
                valid_now, inv_code = self._read_batch_binding_valid(batch)
                if not valid_now:
                    self._invalidate_read_batch(inv_code, settle=True)
                    return
                registered_rid = ""
                if stop_reason:
                    receipt = failure("not_executed", reason=stop_reason, executed=False)
                elif item.state == read_batch.ITEM_READY:
                    outcome = item.outcome or {}
                    if batch.category == "measure":
                        if "_rejected_receipt" in outcome:
                            receipt = dict(outcome["_rejected_receipt"])
                        else:
                            try:
                                receipt = operations.register_numeric_measurement(
                                    self.runtime,
                                    self.session,
                                    batch.shared_payload,
                                    outcome,
                                    caller_id=batch.caller_id,
                                    reverify=True,
                                )
                                registered_rid = str(receipt.get("result_id") or "")
                            except Rejected as exc:
                                receipt = exc.receipt()
                    else:
                        raw_receipt = dict(outcome.get("_receipt") or failure("operation_failed"))
                        state = batch.shared_payload
                        if (raw_receipt.get("ok")
                                and isinstance(state, read_batch.ProjectReadBatchState)
                                and state.verified_status in ("not_found", "content_changed", "error")
                                and state.verified_error is not None):
                            receipt = dict(state.verified_error)
                        else:
                            receipt = raw_receipt
                elif item.state == read_batch.ITEM_FAILED:
                    code = item.error_code or "operation_failed"
                    receipt = failure(code, message=item.error_message or "后台任务失败。", executed=False)
                elif item.state == read_batch.ITEM_CANCELLED:
                    receipt = failure("cancelled", message=item.error_message or "后台计算已取消。", executed=False)
                else:
                    receipt = failure("not_executed", reason=item.error_code or "skipped", executed=False)

                duration = max(0.0, time.time() - item.started_at) if item.started_at else 0.0
                ok, settlement_error = self._settle_one_call(
                    item.call_id, item.name, item.args, receipt, duration=duration
                )
                if not ok:
                    if registered_rid:
                        operations.unregister_measurement(self.runtime, registered_rid)
                    self._invalidate_read_batch("settlement_failed", settle=False)
                    self._handle_error(settlement_error)
                    return
                item.registered_result_id = registered_rid
                batch.mark_delivered(item)
                if self._turn is not None:
                    recovery = getattr(self._turn, "recovery", None)
                    if recovery is not None and getattr(recovery, "stop", ""):
                        stop_reason = str(recovery.stop)
            batch.delivery_wave += 1
            if stop_reason and not batch.all_delivered:
                batch.cancel_remaining(jobs, reason=stop_reason)
                for rem in list(batch.items[batch.next_delivery_index:]):
                    if rem.delivered:
                        continue
                    receipt = failure("not_executed", reason=stop_reason, executed=False)
                    self._settle_one_call(rem.call_id, rem.name, rem.args, receipt, duration=0.0)
                    batch.mark_delivered(rem)

        if not batch.all_delivered:
            batch.submit_available(
                jobs,
                lambda it: self._make_read_batch_worker(batch, it),
                on_event=self._on_read_batch_event,
            )
            return

        self._last_read_batch_metrics = batch.metrics()
        batch.clear_shared_payload()
        self._read_batch = None
        self._read_batch_verify_job = None
        if self.task is not None and self.task.state == WAITING_BACKGROUND:
            try:
                transition(self.task, TASK_RUNNING, "后台只读批处理完成")
            except Exception:
                pass
            self.session.task = self.task.to_dict()
        self._save_session()
        if self.state == "waiting_background":
            try:
                self._set_state("running")
            except Exception:
                self.state = "running"
        self._continue_batch()

    def _invalidate_read_batch(self, reason: str = "cancelled", *, settle: bool = False) -> Optional[read_batch.ReadBatch]:
        batch = self._read_batch
        if batch is None:
            return None
        self._read_batch = None
        jobs = getattr(self.runtime, "jobs", None)
        verify_job = self._read_batch_verify_job
        self._read_batch_verify_job = None
        if verify_job is not None and jobs is not None:
            try:
                jobs.cancel(verify_job.id)
                verify_job.clear_payload()
            except Exception:
                pass
        if jobs is not None:
            batch.invalidate(jobs, reason=reason)
        else:
            batch.invalidated = True
            batch.clear_shared_payload()
        self._last_read_batch_metrics = batch.metrics()
        if settle and self._turn is not None:
            msg = "模型服务、权限或绑定已变更，旧结果已作废。" if reason in ("revoked", "stale_target", "project_changed") else "后台计算已取消。"
            for item in batch.items[batch.next_delivery_index:]:
                if item.delivered:
                    continue
                receipt = failure(reason if reason in ("revoked", "stale_target", "cancelled") else "cancelled",
                                  message=msg, executed=False)
                try:
                    self._turn.settle(item.call_id, item.name, item.args, receipt, session=_TurnAdapter(self))
                    self._record_entry(tool_entry(
                        item.name, item.args, receipt, summary="已取消",
                        time=time.time(), call_id=item.call_id, turn=self._turn_index,
                    ))
                except Exception:
                    pass
                batch.mark_delivered(item)
            if self.task is not None and self.task.state == WAITING_BACKGROUND:
                try:
                    transition(self.task, TASK_RUNNING, msg)
                except Exception:
                    pass
                self.session.task = self.task.to_dict()
            self._save_session()
            if self.state == "waiting_background" and not self._cancelled:
                try:
                    self._set_state("running")
                except Exception:
                    self.state = "running"
            if reason in ("revoked", "stale_target", "project_changed"):
                self._handle_error(Rejected(reason, message=msg))
        return batch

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
            restore_choice = card_flow.decide_restore_choice(normalized)
            if restore_choice == "end":
                self._update_card(card_id, status="resolved", choice={"option": normalized, "text": text[:200]})
                return dict(self.restore_end())
            if restore_choice == "redo_missing":
                self._update_card(card_id, status="resolved", choice={"option": normalized, "text": text[:200]})
                self._restore_choice_cards.pop(card_id, None)
                return dict(self._start_restored_task(list(self._restore_differences), redo=True,
                                                      instruction=text))
            if restore_choice == "rebind":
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
                    new_card = self._record_card(card_flow.build_restore_choice_card(diffs, summary))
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
        if self.restored_question:
            return self.restore_end()
        if self.state == "idle" and self._turn is None:
            return {"ok": True, "state": "idle", "message": "当前没有运行中的回合。"}
        self._cancelled = True
        self._cancel_inflight_request()
        deferred = self._cancel_deferred("stopped")
        batch = self._invalidate_read_batch("stopped", settle=False)
        self._conflict_wait = None
        self._conflict_hold = None
        held, self._held_call = self._held_call, None
        self._pending_batch = []
        if batch is not None:
            receipt = failure("cancelled", message="后台计算已取消。", executed=False)
            for item in batch.items[batch.next_delivery_index:]:
                if item.delivered:
                    continue
                try:
                    if self._turn is not None:
                        self._turn.settle(item.call_id, item.name, item.args, receipt, session=_TurnAdapter(self))
                    self._record_entry(tool_entry(
                        item.name, item.args, receipt,
                        summary="已取消", time=time.time(),
                        call_id=item.call_id, turn=self._turn_index,
                    ))
                except Exception:
                    pass
                batch.mark_delivered(item)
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
        self._cancel_inflight_request()
        self._abandon_deferred("close")
        self._invalidate_read_batch("close", settle=False)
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
        if hasattr(self.config, "remove_listener"):
            try:
                self.config.remove_listener(self._on_config_changed)
            except Exception:
                pass
        self._listeners.clear()


__all__ = ["ChatController"]
