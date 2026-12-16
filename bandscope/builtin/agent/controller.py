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

import json
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import prompts
from .deepseek import MAX_CONTEXT, MIN_CONTEXT, Turn
from .sessions import Session, auto_title, clean_history, jsonable, tool_entry
from .skills import SkillStore
from .task_state import (
    DONE,
    PAUSED,
    PREPARING,
    RUNNING as TASK_RUNNING,
    STOPPED,
    WAITING_ANSWER,
    WAITING_PERMISSION,
    WAITING_PLAN,
    Criterion,
    TaskRecord,
    transition,
)
from .tools import TOOLS, Rejected, failure, toolset

_READ_ONLY_DURING_PLAN = frozenset({
    "get_workspace", "describe_page", "observe_plot", "measure", "preview",
    "inspect_controls", "run_selection_edc", "list_page_types", "list_plugin_actions",
    "describe_plugin_action", "inspect_plugin_contracts", "query_plugin_api",
    "list_projects", "find_project", "read_project_file", "diff_project", "check_project",
    "task_status", "task_stop", "ask_user", "present_plan", "update_goal",
})

_SUMMARY_LIMIT = 300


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
        self._cancelled = False
        self._closed = False
        self._last_call_started = 0.0
        self._card_order: List[str] = []
        self._listeners: List[Any] = []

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
        if state is None:
            if self.state in ("waiting_permission", "waiting_question", "waiting_plan"):
                state = "waiting"
            elif self.state == "running":
                state = "working"
            elif self.state == "error":
                state = "error"
            else:
                state = "idle"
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

    def _record_card(self, card: Dict[str, Any]) -> Dict[str, Any]:
        card = _safe_json(card)
        card.setdefault("status", "open")
        card.setdefault("created", time.time())
        self.cards[card["card_id"]] = card
        if card["card_id"] not in self._card_order:
            self._card_order.append(card["card_id"])
        entry = dict(card)
        entry["time"] = time.time()
        entry["turn"] = self._turn_index
        self.session.entries.append(entry)
        self.session.updated = time.time()
        self._save_session()
        self._emit("card", {"card": card})
        return card

    def _update_card(self, card_id: str, **changes: Any) -> Optional[Dict[str, Any]]:
        card = self.cards.get(card_id)
        if card is None:
            return None
        card.update(_safe_json(changes))
        card["updated"] = time.time()
        entry = dict(card)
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
    def set_work_mode(self, mode: str) -> Dict[str, Any]:
        if mode not in ("analysis", "authoring"):
            return failure("invalid_arguments", field="work_mode", message="未知工作模式。")
        session = self.session
        session.work_mode = mode
        self._save_session()
        self._emit("mode_changed", {"work_mode": mode})
        return {"ok": True, "work_mode": mode}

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
        if effort not in ("off", "low", "medium", "high", "max"):
            return failure("invalid_arguments", field="effort")
        self.effort = effort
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

    def _project_summary(self, session: Session) -> Optional[Dict[str, Any]]:
        project_id = str(session.project_id or "").strip()
        if not project_id:
            return None
        summary: Dict[str, Any] = {"project_id": project_id}
        try:
            listing = self.runtime.projects.list_projects()
            items = listing.get("projects") if isinstance(listing, Mapping) else listing
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping) and str(item.get("project_id") or item.get("id") or "") == project_id:
                        summary.update(dict(item))
                        break
        except Exception:
            pass
        return summary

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

    def send(self, text: str, *, wait: bool = False, timeout: float = 5.0) -> Dict[str, Any]:
        if self._closed:
            return failure("stale_instance", message="Agent 控制器已关闭。")
        if self.state not in ("idle", "error"):
            return failure("busy", message="当前回合尚未结束，请先回答卡片或停止。")
        if self.state == "error":
            self._set_state("idle")
        if self.paused:
            return failure("paused", message="会话已暂停，请先恢复。")
        if self.state == "error":
            self.last_error = ""
        prompt_text = str(text or "").strip()
        if not prompt_text:
            return failure("invalid_arguments", field="text", message="消息不能为空。")
        session = self.session
        try:
            settings = self.config.settings()
        except Rejected as exc:
            self.last_error = str(exc.code)
            self._record_notice("尚未配置可用的模型服务：" + str(exc.code), code=str(exc.code))
            self._set_state("error")
            return failure(str(exc.code), message="请先在设置中配置模型服务。")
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
        try:
            self._begin_turn(prompt_text, settings)
        except Rejected as exc:
            self._handle_error(exc)
            if wait:
                self.wait_idle(timeout=timeout)
            return failure(str(exc.code), message=getattr(exc, "details", {}).get("message", str(exc)))
        if wait:
            self.wait_idle(timeout=timeout)
        return {"ok": True, "session_id": session.id, "turn": self._turn_index, "state": self.state,
                "work_mode": session.work_mode}

    def _begin_turn(self, prompt_text: str, settings: Any) -> None:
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
                "project_id": session.project_id,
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
        self._held_call = None
        self._current_call = None
        self._cancelled = False
        self.last_error = ""
        self._turn_started = time.time()
        self.task = TaskRecord(
            session_id=session.id,
            work_mode=session.work_mode,
            builtin=self.builtin,
            skills=list(self.skills),
            goal=prompt_text,
        )
        session.task = self.task.to_dict()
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

        def _worker() -> None:
            try:
                started = time.time()
                holder["response"] = turn.request(on_delta=None, transport=transport)
                holder["duration"] = time.time() - started
            except Exception as exc:  # noqa: BLE001 - 交给 tick 转为结构化回执
                holder["error"] = exc
            finally:
                self._queue.put(holder)

        thread = threading.Thread(target=_worker, name="bandscope-agent-request", daemon=True)
        self._worker = thread
        self._set_state("running")
        thread.start()

    def tick(self) -> None:
        if self._closed:
            return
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
            except Exception:
                pass
            try:
                session.messages = clean_history(list(turn.messages[1:]))
            except Exception:
                pass
        self._save_session()
        self._turn = None
        self._pending_batch = []
        self._held_call = None
        self._current_call = None
        self._cancelled = False
        self._emit("turn_finished", {"state": state})

    def _finish_reply(self, text: str) -> None:
        self._close_turn(assistant_text=text, state="idle")
        self._set_state("idle")

    # ------------------------------------------------------------------ 批处理
    def _execute_tool(self, name: str, args: Mapping[str, Any]) -> Dict[str, Any]:
        """顶层工具调用：由控制器记录带 call_id/耗时的条目，避免运行时重复写。"""
        previous = getattr(self.runtime, "_suppress_tool_record", False)
        self.runtime._suppress_tool_record = True
        try:
            result = self.runtime.execute_tool(name, args, session_id=self.session_id)
        except Rejected as exc:
            result = exc.receipt()
        except Exception as exc:  # noqa: BLE001
            result = failure("action_failed", message=str(exc)[:300], executed=False)
        finally:
            self.runtime._suppress_tool_record = previous
        return dict(result) if isinstance(result, Mapping) else {}

    def _continue_batch(self) -> None:
        if self._closed or self._cancelled:
            return
        if self.state in ("waiting_permission", "waiting_question", "waiting_plan"):
            return
        if not self._pending_batch:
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
        result = self._execute_tool(name, args)
        result = dict(result) if isinstance(result, Mapping) else {}
        if not isinstance(result.get("ok"), bool):
            result["ok"] = not bool(result.get("error_code"))
        # CHOICE / 交互工具：交宿主处理，模型不能替用户决定。
        if result.get("requires_user_choice") or name in ("ask_user", "present_plan", "update_goal", "propose_skill"):
            self._handle_interaction(call_id, name, args, result)
            return
        if result.get("requires_ui_confirm"):
            op_class = str(result.get("decision", {}).get("op_class") or result.get("op_class") or "")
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
        if turn is not None:
            try:
                turn.settle(call_id, name, args, dict(result), session=_TurnAdapter(self))
            except Exception:
                pass
        session = self.session
        entry = tool_entry(
            name, args, dict(result),
            summary=self._tool_summary(name, result),
            time=time.time(), call_id=call_id, duration=duration, turn=self._turn_index,
        )
        self._record_entry(entry)
        if turn is not None:
            try:
                session.messages = clean_history(list(turn.messages[1:]))
                session.tokens = max(int(session.tokens or 0), int(turn.tokens or 0))
                session.context_tokens = int(turn.used or 0)
            except Exception:
                pass
            self._save_session()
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
                "version": 1,
                "plan": plan,
                "status": "open",
            })
            self._held_call = {"call_id": call_id, "name": name, "args": dict(args), "card_id": card["card_id"]}
            self._set_state("waiting_plan")
            return
        if name == "update_goal":
            criteria = [Criterion.from_dict(item) for item in (args.get("criteria") or ())]
            criteria = [item for item in criteria if item is not None]
            if self.task is None:
                self.task = TaskRecord(session_id=self.session_id, work_mode=self.session.work_mode, builtin="goal")
            self.task.criteria = criteria
            status = str(args.get("status") or "continue")
            reason = str(args.get("reason") or "")
            self.task.reason = reason[:2000]
            if status == "complete" and all(item.state == "passed" for item in criteria) and criteria:
                try:
                    transition(self.task, DONE)
                except Exception:
                    pass
            elif status == "blocked":
                try:
                    transition(self.task, "blocked")
                except Exception:
                    pass
            self.session.task = self.task.to_dict()
            self._record_card({
                "kind": "goal",
                "card_id": _card_id("goal"),
                "goal": self.task.goal,
                "status": status,
                "criteria": [item.to_dict() for item in criteria],
                "reason": reason,
                "usage": {"tokens": int(self.session.tokens or 0), "context_tokens": int(self.session.context_tokens or 0)},
            })
            receipt = {
                "ok": True,
                "status": status,
                "criteria": [item.to_dict() for item in criteria],
                "reason": reason,
                "message": "已记录验收条件状态。",
            }
            # update_goal 属于 CHOICE 工具但由宿主核对；立即结算以便继续同一批后续步骤。
            turn = self._turn
            if turn is not None:
                try:
                    turn.settle(call_id, name, args, receipt, session=_TurnAdapter(self))
                except Exception:
                    pass
            self._record_entry(tool_entry(name, args, receipt, summary=self._tool_summary(name, receipt),
                                          time=time.time(), call_id=call_id, turn=self._turn_index))
            self._current_call = None
            self._held_call = None
            self._continue_batch()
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
            turn = self._turn
            if turn is not None:
                try:
                    turn.settle(call_id, name, args, receipt, session=_TurnAdapter(self))
                except Exception:
                    pass
            self._record_entry(tool_entry(name, args, receipt, summary=self._tool_summary(name, receipt),
                                          time=time.time(), call_id=call_id, turn=self._turn_index))
            self._current_call = None
            self._continue_batch()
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
                values = [str(item) for item in (raw.get("values") or raw.get("selection") or []) if str(item).strip()]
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
        if normalized in ("approve", "accept", "execute", "confirm", "run"):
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
    def _maybe_plugin_card(self, name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if name not in ("write_project_file", "delete_project_file", "check_project",
                        "test_project", "test_plugin_interaction", "load_project",
                        "reload_project", "rollback_project", "diff_project"):
            return
        project_id = str((args or {}).get("project_id") or "").strip()
        if not project_id or not result.get("ok"):
            return
        summary = self._project_summary_for(project_id)
        existing = next((card for card in self.cards.values()
                         if card.get("kind") == "plugin" and card.get("project_id") == project_id), None)
        data = {
            "kind": "plugin",
            "card_id": existing["card_id"] if existing else _card_id("plugin"),
            "project_id": project_id,
            "project": summary,
            "last_action": name,
            "last_receipt": {key: result.get(key) for key in ("ok", "code", "message", "passed", "content_sha256", "digest") if key in result},
            "status": "open" if result.get("ok") else "error",
        }
        if existing:
            self._update_card(existing["card_id"], **{k: v for k, v in data.items() if k != "card_id"})
        else:
            self._record_card(data)

    def _project_summary_for(self, project_id: str) -> Dict[str, Any]:
        try:
            listing = self.runtime.projects.list_projects()
            items = listing.get("projects") if isinstance(listing, Mapping) else listing
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping) and str(item.get("project_id") or item.get("id") or "") == project_id:
                        return dict(item)
        except Exception:
            pass
        return {"project_id": project_id}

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
            return failure("action_failed", message=str(getattr(exc, "message", exc))[:300])
        self._update_card(card_id, status="saved", skill_id=getattr(saved, "skill_id", None) or card.get("skill_id"),
                          resolved=time.time())
        return {"ok": True, "saved": True, "skill_id": getattr(saved, "skill_id", None)}

    # ------------------------------------------------------------------ 控制
    def pause(self) -> Dict[str, Any]:
        if self.state == "idle":
            return {"ok": True, "state": self.state}
        self.paused = True
        if self._turn is not None:
            try:
                self._set_state("paused")
            except Exception:
                self.state = "paused"
        return {"ok": True, "state": self.state}

    def resume(self) -> Dict[str, Any]:
        if not self.paused:
            return {"ok": True, "state": self.state}
        self.paused = False
        return {"ok": True, "state": self.state}

    def stop(self) -> Dict[str, Any]:
        if self.state == "idle" and self._turn is None:
            return {"ok": True, "state": "idle", "message": "当前没有运行中的回合。"}
        self._cancelled = True
        held, self._held_call = self._held_call, None
        self._pending_batch = []
        if held is not None and self._turn is not None:
            result = failure("cancelled", message="用户停止了当前任务。", executed=False)
            try:
                self._turn.settle(held["call_id"], held["name"], held["args"], result, session=_TurnAdapter(self))
            except Exception:
                pass
        for card_id in list(self.cards):
            card = self.cards.get(card_id)
            if card is not None and card.get("status") == "open":
                self._update_card(card_id, status="cancelled", resolved=time.time())
        self.plan_pending = False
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
        for card_id in list(self.cards):
            card = self.cards.get(card_id)
            if card is not None and card.get("status") == "open":
                card["status"] = "cancelled"
        self._pending_batch = []
        self._held_call = None
        self._turn = None
        self._listeners.clear()


__all__ = ["ChatController"]
