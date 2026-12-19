# -*- coding: utf-8 -*-
"""builtin.agent 运行时：多会话并行、目标绑定、冲突协调、动态工具目录与服务编排。

全部宿主操作只经冻结契约声明的 core.* 服务方法与 ctx 贡献注册表；不导入
bandscope.app.*，也不访问旧主窗口私有字段。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.agent import (
    AgentToolContribution,
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
)
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
)

from . import contracts_introspection, operations, target as target_module
from .auth import AuthorizationManager
from .config import AgentConfig
from .conflicts import (
    ACTION_ALLOW,
    ACTION_ASK,
    ACTION_FORK_DRAFT,
    ACTION_PAUSE_ASK,
    ACTION_RENAME,
    ConflictCoordinator,
    Decision,
    EFFECT_CREATE,
    EFFECT_DATA,
    EFFECT_DISPLAY,
    EFFECT_EXPORT,
    EFFECT_PLUGIN_PROJECT,
    EFFECT_PLUGIN_TRIAL,
    EFFECT_VIEW,
    Operation,
)
from .jobs import JobRunner
from .one_shot import FakeRunner, expected_rank_for, isolation_status, run_oneshot
from .project_groups import ProjectGroupStore
from .projects import ProjectService, TrialHost
from .recovery import admit
from .sessions import Session, SessionStore, auto_title, clean_history, jsonable, tool_entry
from .target import (
    CURRENT_MISSING_MESSAGE,
    TaskBinding,
    build_binding,
    current_display,
    display_page_request,
    invalid_reason,
    make_target,
    normalize_target,
    revision_of,
    target_label,
)
from .tools import TOOLS, Rejected, Tool, classify_op_class, failure, is_write


#: 仅这两个内置工具的 FIRST_LOAD / RELOAD 由工程服务内部按「静态检查 + 离屏自测摘要」裁决；
#: 任何经 agent.tools 贡献的工具（即使声明 FIRST_LOAD / RELOAD）都必须走统一授权门。
BUILTIN_PROJECT_GATE_TOOLS = frozenset({"load_project", "reload_project"})


def _receipt_dict(receipt: Any) -> Dict[str, Any]:
    if receipt is None:
        return {"ok": False, "error_code": "input_unavailable", "message": "操作未执行。"}
    if isinstance(receipt, Mapping):
        return dict(receipt)
    if hasattr(receipt, "to_dict"):
        try:
            return dict(receipt.to_dict())
        except Exception:
            pass
    return {
        "ok": bool(getattr(receipt, "ok", False)),
        "code": str(getattr(receipt, "code", "")),
        "message": str(getattr(receipt, "message", "")),
    }


def _axis_brief(axis: Any) -> Dict[str, Any]:
    values = np.asarray(getattr(axis, "values", np.asarray([], dtype=float)), dtype=np.float64)
    unit = str(getattr(axis, "unit", "") or "")
    entry: Dict[str, Any] = {
        "role": str(getattr(axis, "role", "") or ""),
        "label": str(getattr(axis, "label", "") or ""),
        "unit": unit,
        "calibrated": bool(unit.strip()),
        "size": int(values.size),
    }
    finite = values[np.isfinite(values)]
    if finite.size:
        entry["minimum"] = float(np.min(finite))
        entry["maximum"] = float(np.max(finite))
    return entry


def _snapshot_brief(snapshot: Any) -> Dict[str, Any]:
    if snapshot is None:
        return {"available": False}
    array = np.asarray(getattr(snapshot, "array", np.asarray([])))
    axes = [_axis_brief(axis) for axis in (getattr(snapshot, "axes", ()) or ())]
    info: Dict[str, Any] = {
        "available": True,
        "kind": str(getattr(getattr(snapshot, "kind", ""), "value", getattr(snapshot, "kind", ""))),
        "scope": str(getattr(getattr(snapshot, "scope", ""), "value", getattr(snapshot, "scope", ""))),
        "source_id": str(getattr(snapshot, "source_id", "") or ""),
        "shape": [int(size) for size in array.shape],
        "dtype": array.dtype.name,
        "finite": int(np.count_nonzero(np.isfinite(array))),
        "total": int(array.size),
        "axes": axes,
    }
    scan = getattr(snapshot, "scan", None)
    if scan is not None:
        scan_values = np.asarray(getattr(scan, "values", []))
        info["scan"] = {
            "scan_type": str(getattr(scan, "scan_type", "") or ""),
            "label": str(getattr(scan, "label", "") or ""),
            "unit": str(getattr(scan, "unit", "") or ""),
            "size": int(scan_values.size),
        }
    if array.size and np.isfinite(array).any():
        finite = array[np.isfinite(array)]
        info["minimum"] = float(np.min(finite))
        info["maximum"] = float(np.max(finite))
    return info


class _PassiveCancel:
    cancelled = False

    def raise_if_cancelled(self) -> None:
        return None

    def is_set(self) -> bool:
        return False


class AgentRuntime:
    """One plugin instance worth of agent state: sessions, tools, auth, projects."""

    def __init__(
        self,
        ctx: Any,
        *,
        workspace: Any = None,
        data: Any = None,
        canvas: Any = None,
        shell: Any = None,
        compute: Any = None,
        persistence: Any = None,
        export: Any = None,
        trial_host: Optional[TrialHost] = None,
        confirm_callback: Optional[Any] = None,
        choice_callback: Optional[Any] = None,
        export_dir: Optional[str | Path] = None,
        selftest_runner: Optional[Any] = None,
        oneshot_runner_factory: Optional[Any] = None,
        session_root: Optional[str | Path] = None,
        app_version: Optional[str] = None,
        bundled_root: Optional[str | Path] = None,
        product_manifest_path: Optional[str | Path] = None,
        provider_store: Optional[Any] = None,
    ) -> None:
        self.ctx = ctx
        self.plugin_id = str(getattr(ctx, "plugin_id", "builtin.agent") or "builtin.agent")
        data_dir_value = getattr(ctx, "data_dir", None)
        self.data_dir = Path(data_dir_value) if data_dir_value is not None else Path.cwd() / ".local" / "agent-data"
        try:
            self.settings = ctx.settings_store()
        except Exception:
            self.settings = None
        self.workspace = workspace
        self.data = data
        self.canvas = canvas
        self.shell = shell
        self.compute = compute
        self.persistence = persistence
        self.export = export
        self.auth = AuthorizationManager(settings_store=self.settings)
        self.projects = ProjectService(
            self.data_dir,
            authorization=self.auth,
            trial_host=trial_host,
            selftest_runner=selftest_runner,
            app_version=app_version or "2.0.0",
            bundled_root=Path(bundled_root) if bundled_root is not None else None,
            product_manifest_path=Path(product_manifest_path) if product_manifest_path is not None else None,
        )
        self.sessions_store = SessionStore(Path(session_root) if session_root is not None else self.data_dir / "sessions")
        self.project_groups = ProjectGroupStore(self.data_dir / "project_groups.json")
        self._sessions: Dict[str, Session] = {}
        self.active_session_id: str = ""
        self.conflicts = ConflictCoordinator()
        self.jobs = JobRunner()
        self._drafts: Dict[str, str] = {}
        self._session_summaries: Dict[str, Dict[str, Any]] = {}
        self._session_sources: Dict[str, set] = {}
        self.viewed_session_id: Optional[str] = None
        self._mcp_pairs: Dict[str, List[Any]] = {}
        self._conflict_fork_notices: List[Dict[str, Any]] = []
        self._provider_store = provider_store
        self._config: Optional[AgentConfig] = None
        self.skill_store: Any = None
        self._controllers: Dict[str, Any] = {}
        self._measure_results: Dict[str, Dict[str, Any]] = {}
        self._committed_results: Dict[Tuple[str, str], str] = {}
        self._request_cache: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
        self._images: Dict[str, bytes] = {}
        self._plot_refs: Dict[str, Dict[str, Any]] = {}
        self._pet_state: str = "idle"
        self._suppress_tool_record = False
        self.confirm_callback = confirm_callback
        self.confirm_mcp_image = None
        self.choice_callback = choice_callback
        self.export_dir: Optional[Path] = Path(export_dir) if export_dir is not None else None
        self.oneshot_runner_factory = oneshot_runner_factory
        self.oneshot_timeout = 30.0
        self.mcp_bridge: Any = None
        self.mcp_target: str = ""
        self.mcp_handler_unregister: Optional[Any] = None
        self._pet_labels: List[Any] = []
        self._panel: Any = None
        self._closed = False
        self._interactions: Dict[str, Dict[str, Any]] = {}
        self._pending_confirmations: List[Dict[str, Any]] = []
        self._tool_calls = 0
        self._last_error = ""
        self._restored_projects_state: Dict[str, Any] = {}
        self._ensure_default_session()

    # ------------------------------------------------------------------ 基础状态
    @property
    def config(self) -> AgentConfig:
        if self._config is None:
            self._config = AgentConfig(
                settings=self.settings,
                store=self._provider_store,
                sessions=self.sessions_store,
            )
        return self._config

    def set_provider_store(self, store: Any) -> None:
        """测试/宿主注入隔离的提供者存储（不触碰真实凭据管理器）。"""
        self._provider_store = store
        self._config = None
        self._controllers.clear()

    def controller(self, session_id: Optional[str] = None) -> Any:
        """返回某会话的聊天回合控制器（按会话持久，不跨会话串状态）。"""
        from .controller import ChatController

        session = self._session_or_active(session_id)
        if session is None:
            session = self.active_session()
        ctrl = self._controllers.get(session.id)
        if ctrl is None:
            ctrl = ChatController(self, session_id=session.id, skill_store=getattr(self, "skill_store", None))
            self._controllers[session.id] = ctrl
        self.ensure_tick_scheduler()
        return ctrl

    # ------------------------------------------------------------------ 后台推进调度（并行会话）
    def ensure_tick_scheduler(self) -> Any:
        """窗口无关的 tick 调度：所有未关闭会话都在后台继续推进。"""
        timer = getattr(self, "_tick_timer", None)
        if timer is not None:
            try:
                if timer.isActive():
                    return timer
            except Exception:
                self._tick_timer = None
        try:
            from PyQt5 import QtCore
            if QtCore.QCoreApplication.instance() is None:
                return None
            timer = QtCore.QTimer()
            timer.setInterval(40)
            timer.timeout.connect(self.tick_controllers)
            timer.start()
            self._tick_timer = timer
        except Exception:
            self._tick_timer = None
            timer = None
        return timer

    def tick_controllers(self) -> None:
        """推进每一个未关闭的会话控制器；单个会话故障不影响其他会话。"""
        if getattr(self, "_closed", False):
            return
        for session_id, ctrl in list(self._controllers.items()):
            if ctrl is None or getattr(ctrl, "_closed", False):
                continue
            try:
                ctrl.tick()
            except Exception:
                pass

    def take_image(self, image_id: str) -> Optional[bytes]:
        return self._images.pop(str(image_id or ""), None)

    def healthy(self) -> bool:
        return not self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        timer = getattr(self, "_tick_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
            self._tick_timer = None
        try:
            self.jobs.close()
        except Exception:
            pass
        try:
            self.stop_mcp()
        except Exception:
            pass
        try:
            if self.mcp_handler_unregister is not None:
                self.mcp_handler_unregister()
                self.mcp_handler_unregister = None
        except Exception:
            pass
        for ctrl in list(self._controllers.values()):
            try:
                ctrl.close()
            except Exception:
                pass
        self._controllers.clear()
        self._pet_labels.clear()
        self.close_panel()
        for session in list(self._sessions.values()):
            try:
                self.conflicts.release_session(session.id)
            except Exception:
                pass
        self._drafts.clear()
        self._session_summaries.clear()
        self._mcp_pairs.clear()
        self._conflict_fork_notices.clear()
        self.viewed_session_id = None

    def _ensure_default_session(self) -> Session:
        if not self._sessions:
            return self.create_session("新对话", activate=True, persist=False)
        session = self._sessions.get(self.active_session_id)
        if session is None:
            session = next(iter(self._sessions.values()))
            self.active_session_id = session.id
        return session

    def active_session(self) -> Session:
        return self._ensure_default_session()

    def create_session(self, title: str = "新对话", *, work_mode: str = "analysis", activate: bool = True,
                       persist: bool = True) -> Session:
        session = Session(title=str(title or "新对话")[:60], work_mode=work_mode if work_mode in ("analysis", "authoring") else "analysis")
        self._sessions[session.id] = session
        self.conflicts.register_session(session.id)
        if activate or not self.active_session_id:
            self.active_session_id = session.id
        if persist:
            try:
                self.sessions_store.save(session)
            except Exception:
                pass
        return session

    def load_session(self, session_id: str) -> Optional[Session]:
        session = self._sessions.get(session_id)
        if session is not None:
            return session
        loaded = self.sessions_store.load(session_id)
        if loaded is not None:
            self._sessions[loaded.id] = loaded
            self.conflicts.register_session(loaded.id)
        return loaded

    def switch_session(self, session_id: str) -> Dict[str, Any]:
        session = self.load_session(session_id)
        if session is None:
            return failure("not_found", message=f"找不到会话 {session_id}。")
        self.active_session_id = session.id
        self.conflicts.register_session(session.id)
        return {"ok": True, "session_id": session.id, "title": session.title}

    def close_session(self, session_id: str) -> Dict[str, Any]:
        # 收尾该会话的控制器：先停止回合（写入停止回执）再关闭并移除监听，避免后台残留。
        controller = self._controllers.pop(str(session_id or ""), None)
        if controller is not None:
            try:
                controller.stop()
            except Exception:
                pass
            try:
                controller.close()
            except Exception:
                pass
        session = self._sessions.pop(session_id, None)
        self.conflicts.release_session(session_id)
        for job in self.jobs.cancel_session(session_id):
            try:
                job.cancel()
            except Exception:
                pass
        self._drafts.pop(str(session_id or ""), None)
        self._session_summaries.pop(str(session_id or ""), None)
        self._session_sources.pop(str(session_id or ""), None)
        for grant in self._mcp_pairs.pop(str(session_id or ""), []) or ():
            try:
                if getattr(grant, "active", True) and hasattr(grant, "revoke"):
                    grant.revoke()
            except Exception:
                pass
        if self.active_session_id == session_id:
            self.active_session_id = ""
            self._ensure_default_session()
        return {"ok": session is not None, "session_id": session_id}

    def list_sessions_summary(self) -> List[Dict[str, Any]]:
        sessions: List[Session] = list(self._sessions.values())
        if self.sessions_store.root.is_dir():
            for saved in self.sessions_store.list():
                if saved.id not in self._sessions:
                    sessions.append(saved)
        sessions.sort(key=lambda item: float(getattr(item, "updated", 0.0) or 0.0), reverse=True)
        return [
            {
                "session_id": item.id,
                "title": item.title,
                "work_mode": item.work_mode,
                "project_id": item.project_id,
                "active": item.id == self.active_session_id,
                "target": item.target,
                "updated": item.updated,
                "tokens": int(item.tokens or 0),
                "context_tokens": int(item.context_tokens or 0),
                "unread": bool(self._summary(item.id).get("unread")),
                "state": (self._summary(item.id).get("state")
                          or (item.task.get("state") if isinstance(item.task, Mapping) else None)),
                "has_task": bool(isinstance(item.task, Mapping) and item.task.get("state") not in ("done", "stopped", None)),
            }
            for item in sessions
        ]

    # ------------------------------------------------------------------ 会话宿主状态
    def _summary(self, session_id: str) -> Dict[str, Any]:
        key = str(session_id or "")
        summary = self._session_summaries.get(key)
        if summary is None:
            summary = {
                "session_id": key, "unread": False, "state": None,
                "running": False, "pending_cards": [], "title": "",
                "updated": 0.0, "last_type": "",
            }
            self._session_summaries[key] = summary
        return summary

    def _record_summary_event(self, topic: str, payload: Mapping[str, Any]) -> None:
        if not isinstance(payload, Mapping):
            return
        session_id = str(payload.get("session_id") or "")
        if not session_id:
            return
        summary = self._summary(session_id)
        event_type = str(topic or "").rsplit(".", 1)[-1]
        summary["updated"] = time.time()
        summary["last_type"] = event_type
        meaningful = False
        if event_type == "state":
            state = payload.get("state")
            previous = summary.get("state")
            summary["state"] = state
            summary["running"] = state not in ("idle", "error", None)
            meaningful = state != previous
            session = self._sessions.get(session_id)
            controller = self._controllers.get(session_id)
            if controller is not None:
                pending = [
                    card_id for card_id, card in (getattr(controller, "cards", {}) or {}).items()
                    if isinstance(card, Mapping) and card.get("status") == "open"
                    and card.get("kind") in ("question", "plan", "permission", "choice", "skill")
                ]
                summary["pending_cards"] = pending
            if session is not None and session.title:
                summary["title"] = session.title
        elif event_type in ("entry", "card", "card_updated", "notice", "approval"):
            meaningful = True
            if event_type in ("card", "card_updated"):
                card = payload.get("card") if isinstance(payload.get("card"), Mapping) else {}
                card_id = str(card.get("card_id") or "")
                pending = list(summary.get("pending_cards") or [])
                waiting_kind = card.get("kind") in ("question", "plan", "permission", "choice", "skill")
                if card_id and waiting_kind and card.get("status") == "open":
                    if card_id not in pending:
                        pending.append(card_id)
                elif card_id:
                    pending = [item for item in pending if item != card_id]
                summary["pending_cards"] = pending
            entry = payload.get("entry") if isinstance(payload.get("entry"), Mapping) else {}
            if event_type == "entry" and entry.get("kind") == "assistant":
                summary["last_type"] = "assistant"
        if meaningful and session_id != str(self.viewed_session_id or ""):
            if not summary.get("unread"):
                summary["unread"] = True
                self._publish("builtin.agent.unread", {"session_id": session_id, "unread": True})

    def set_viewed_session(self, session_id: Optional[str]) -> Optional[str]:
        self.viewed_session_id = str(session_id) if session_id else None
        if self.viewed_session_id:
            summary = self._summary(self.viewed_session_id)
            summary["unread"] = False
        for sid, controller in list(self._controllers.items()):
            if controller is None:
                continue
            try:
                controller.viewed = self.viewed_session_id is None or str(sid) == self.viewed_session_id
            except Exception:
                pass
        self._refresh_pet()
        return self.viewed_session_id

    def mark_unread(self, session_id: Optional[str]) -> None:
        if session_id:
            self._summary(str(session_id))["unread"] = True
            self._refresh_pet()

    def clear_unread(self, session_id: Optional[str]) -> None:
        if session_id:
            self._summary(str(session_id))["unread"] = False
            self._refresh_pet()

    def session_summary(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        key = str(session_id or "")
        if not key:
            return None
        summary = self._summary(key)
        copy = dict(summary)
        pending = list(summary.get("pending_cards") or [])
        controller = self._controllers.get(key)
        if controller is not None:
            cards = getattr(controller, "cards", {}) or {}
            for card_id, card in cards.items():
                if not isinstance(card, Mapping):
                    continue
                if card.get("status") == "open" and card.get("kind") in (
                        "question", "plan", "permission", "choice", "skill"):
                    if card_id not in pending:
                        pending.append(card_id)
                else:
                    pending = [item for item in pending if item != card_id]
            if getattr(controller, "state", None):
                copy["state"] = controller.state
        copy["pending_cards"] = pending
        session = self._sessions.get(key)
        if session is not None:
            copy["title"] = session.title
        return copy

    def unread_sessions(self) -> List[str]:
        return [sid for sid, summary in self._session_summaries.items() if summary.get("unread")]

    def available_source_ids(self) -> List[str]:
        if self.workspace is None:
            return []
        try:
            return [str(getattr(item, "source_id", "") or "") for item in (self.workspace.list_sources() or ())
                    if getattr(item, "source_id", None)]
        except Exception:
            return []

    def selected_sources(self, session_id: Optional[str] = None, *,
                         available: Optional[Sequence[str]] = None) -> List[str]:
        key = str(session_id or self.active_session_id or "")
        if available is None:
            available = self.available_source_ids()
        selected = self._session_sources.get(key)
        if selected is None:
            # 旧版新对话没有预选来源。显式绑定过目标的会话只带入该目标的来源。
            session = self.load_session(key)
            target = getattr(session, "target", None) or {}
            selected = {target.get("source_id")} if target.get("source_id") else set()
            self._session_sources[key] = selected
        selected.intersection_update(available)
        return sorted(selected)

    def toggle_source(self, session_id: Optional[str], source_id: str, on: bool) -> List[str]:
        key = str(session_id or self.active_session_id or "")
        source_id = str(source_id or "")
        if not key or not source_id:
            return self.selected_sources(key)
        selected = set(self._session_sources.get(key) or set())
        if on:
            selected.add(source_id)
        else:
            selected.discard(source_id)
        self._session_sources[key] = selected
        return sorted(selected)

    def set_export_directory(self, path: Any) -> Dict[str, Any]:
        if path in (None, ""):
            self.export_dir = None
            try:
                self.config.set_directory(None)
            except Exception:
                pass
            return {"ok": True, "directory": None}
        try:
            resolved = Path(str(path)).resolve(strict=True)
        except OSError:
            return failure("invalid_directory", message="导出目录不存在或无法访问。")
        if not resolved.is_dir():
            return failure("invalid_directory", message="请选择一个存在的导出目录。")
        self.export_dir = resolved
        try:
            self.config.set_directory(str(resolved))
        except Exception:
            pass
        return {"ok": True, "directory": str(resolved)}

    def add_listener(self, callback: Any) -> None:
        listeners = getattr(self, "_runtime_listeners", None)
        if listeners is None:
            listeners = []
            self._runtime_listeners = listeners
        if callable(callback) and callback not in listeners:
            listeners.append(callback)

    def remove_listener(self, callback: Any) -> None:
        listeners = getattr(self, "_runtime_listeners", None)
        if isinstance(listeners, list) and callback in listeners:
            try:
                listeners.remove(callback)
            except ValueError:
                pass

    def draft_for(self, session_id: Optional[str]) -> str:
        return self._drafts.get(str(session_id or ""), "")

    def set_draft(self, session_id: Optional[str], text: Any) -> None:
        if not session_id:
            return
        self._drafts[str(session_id)] = "" if text is None else str(text)

    def pair_mcp_session(self, client: str) -> Any:
        from .mcp import McpSession
        return McpSession(self, client)

    def mcp_pairs_for(self, session_id: Optional[str]) -> List[Any]:
        return list(self._mcp_pairs.get(str(session_id or ""), ()))

    def _register_mcp_pair(self, session_id: str, grant: Any) -> None:
        self._mcp_pairs.setdefault(str(session_id or ""), []).append(grant)

    def append_session_entry(self, session: Session, entry: Mapping[str, Any]) -> None:
        session.entries.append(dict(entry))
        session.updated = time.time()
        try:
            self.sessions_store.save(session)
        except Exception:
            pass

    def update_session_title(self, session: Session, text: str) -> None:
        if session.title in ("", "新对话"):
            session.title = auto_title(str(text or ""))

    # ------------------------------------------------------------------ 目标绑定
    def pin_current_target(self, session_id: Optional[str] = None, text: str = "") -> Dict[str, Any]:
        session = self._session_or_active(session_id)
        if session is None:
            return failure("not_found")
        display = current_display(self.workspace)
        if display is None:
            return failure("no_source_page", message=CURRENT_MISSING_MESSAGE)
        target = make_target(self.workspace, display.get("source_id"), display.get("page_id"))
        if target is None:
            target = normalize_target({**display, "pinned_at": time.time()})
        if target is None:
            return failure("no_source_page", message=CURRENT_MISSING_MESSAGE)
        return self._bind_target(session, target)

    def set_session_target(self, session_id: Optional[str], source_id: str, page_id: str) -> Dict[str, Any]:
        session = self._session_or_active(session_id)
        if session is None:
            return failure("not_found")
        target = make_target(self.workspace, source_id, page_id)
        if target is None:
            return failure("page_not_found", message="找不到目标页面。")
        return self._bind_target(session, target)

    def _bind_target(self, session: Session, target: Dict[str, Any]) -> Dict[str, Any]:
        session.target = target
        # 显式指定页面时，会话可能已打开。只带入这一个来源，避免改动其他会话。
        if session.id in self._session_sources and target.get("source_id"):
            self._session_sources[session.id].add(target["source_id"])
        return {"ok": True, "session_id": session.id, "target": target}

    def _live_page_state(self, page_id: str, *, snapshot: Any = None, view_id: str = "") -> Dict[str, Any]:
        """Collect live selection identities, creation revision, and frame indices for a page."""
        if not view_id:
            page_views = self._page_views(page_id)
            if page_views:
                view_id = str(getattr(page_views[0], "view_id", "") or "")
        if snapshot is None:
            snapshot, snap_view_id = self._snapshot_for_page(page_id)
            if not view_id and snap_view_id:
                view_id = snap_view_id
        selections: List[Dict[str, Any]] = []
        selection_ids: List[str] = []
        selection_revision = 0
        if self.shell is not None and (view_id or page_id):
            try:
                kwargs: Dict[str, Any] = {}
                if view_id:
                    kwargs["view_id"] = view_id
                if page_id:
                    kwargs["page_id"] = page_id
                receipt = self.shell.execute_command("builtin.crop_selection:list_selections", **kwargs)
                inner = getattr(receipt, "result", None)
                body = _receipt_dict(inner) if inner is not None else _receipt_dict(receipt)
                if isinstance(body, Mapping):
                    selection_revision = int(body.get("creation_revision") or 0)
                    entries = body.get("entries")
                    if isinstance(entries, list):
                        for item in entries:
                            if not isinstance(item, Mapping) or item.get("selection_id") is None:
                                continue
                            sid = str(item.get("selection_id"))
                            selection_ids.append(sid)
                            sel = item.get("selection") if isinstance(item.get("selection"), Mapping) else {}
                            selections.append({
                                "selection_id": sid,
                                "instance_uid": int(item.get("instance_uid") or 0),
                                "name": str(item.get("name") or ""),
                                "label": str(item.get("label") or f"Z{sid}"),
                                "axes": list(sel.get("axes") or ()),
                                "bounds": list(sel.get("bounds") or ()),
                            })
            except Exception:
                selections = []
                selection_ids = []
                selection_revision = 0
        frame_indices: List[int] = []
        if snapshot is not None:
            metadata = getattr(snapshot, "metadata", None)
            if isinstance(metadata, Mapping):
                time_range = metadata.get("time_range")
                if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
                    try:
                        frame_indices = [int(time_range[0]), int(time_range[1])]
                    except (TypeError, ValueError):
                        frame_indices = []
                frame_index = metadata.get("frame_index")
                if not frame_indices and isinstance(frame_index, int) and not isinstance(frame_index, bool):
                    frame_indices = [int(frame_index), int(frame_index)]
            if not frame_indices:
                direct = getattr(snapshot, "frame_index", None)
                if isinstance(direct, int) and not isinstance(direct, bool):
                    frame_indices = [int(direct), int(direct)]
        revision = revision_of(
            self.workspace,
            page_id,
            selections=selections,
            selection_revision=selection_revision,
            frame_indices=frame_indices if frame_indices else None,
        )
        return {
            "view_id": view_id,
            "snapshot": snapshot,
            "selections": selections,
            "selection_ids": selection_ids,
            "selection_revision": selection_revision,
            "frame_indices": frame_indices,
            "revision": revision,
        }

    def page_revision(self, page_id: str) -> str:
        """Compute live page revision including selection identities and active frame."""
        if self.workspace is None or not page_id:
            return ""
        return str(self._live_page_state(str(page_id)).get("revision") or "")

    def session_binding(self, session: Optional[Session]) -> Optional[TaskBinding]:
        if session is None or not isinstance(session.target, Mapping):
            return None
        if not self.source_selected(session, session.target.get("source_id")):
            return None
        page_id = str(session.target.get("page_id") or "")
        if page_id and self.workspace is not None:
            live = self._live_page_state(page_id)
            return build_binding(
                self.workspace,
                session.target,
                selection_ids=live["selection_ids"],
                frame_indices=live["frame_indices"],
                revision=live["revision"],
            )
        return build_binding(self.workspace, session.target)

    def source_selected(self, session: Optional[Session], source_id: Optional[str]) -> bool:
        """对话窗选择按会话隔离。没有对话窗的调用沿用调用方自身的授权。"""
        selected = self._session_sources.get(session.id) if session is not None else None
        return selected is None or not source_id or str(source_id).strip() in selected

    def _check_tool_sources(self, session: Optional[Session], name: str, args: Mapping[str, Any]) -> None:
        if not session or session.id not in self._session_sources or self.workspace is None:
            return

        def require(source_id: Any) -> None:
            if not self.source_selected(session, source_id):
                raise Rejected("not_authorized", message="请先在对话窗的「数据源」中勾选目标数据源。")

        require(args.get("source_id"))
        if name.startswith("builtin.crop_selection:") and not args.get("view_id"):
            require(getattr(self.workspace.active_view(), "source_id", None))
        pages = {str(args[key]).strip() for key in ("page_id", "parent_page_id", "other_page_id", "source_page_id") if args.get(key)}
        if name in ("describe_page", "observe_plot", "measure", "preview", "commit_result",
                    "inspect_controls", "operate_control", "run_selection_edc", "export_1d", "export_map",
                    "oneshot_input"):
            if name != "oneshot_input" or not args.get("source_id"):
                pages.add(self.target_page_id(args, session))
        if name == "manage_view":
            action = args.get("action")
            if action in ("duplicate", "new", "open", "bind", "activate_page", "delete_page", "rename"):
                pages.add(self.target_page_id(args, session))
            if action in ("close", "swap", "bind", "activate_view", "zoom", "unzoom", "refresh") and not args.get("view_id"):
                require(getattr(self.workspace.active_view(), "source_id", None))
        if name == "create_result" and not args.get("source_id") and not args.get("parent_page_id"):
            require(getattr(self.workspace.active_page(), "source_id", None))
        for page_id in pages:
            if page_id:
                require(getattr(self.workspace.get_page(str(page_id).strip()), "source_id", None))
        views = {str(args[key]).strip() for key in ("view_id", "other_view_id", "target_view_id") if args.get(key)}
        if views:
            for view in self.workspace.list_views():
                if view.view_id in views:
                    require(view.source_id)

    def _session_or_active(self, session_id: Optional[str] = None) -> Optional[Session]:
        if session_id:
            return self.load_session(str(session_id))
        return self.active_session()

    def target_page_id(self, args: Mapping[str, Any], session: Optional[Session]) -> Optional[str]:
        page_id = args.get("page_id")
        if isinstance(page_id, str) and page_id.strip():
            return page_id.strip()
        if session is not None and isinstance(session.target, Mapping):
            value = session.target.get("page_id")
            if isinstance(value, str) and value.strip():
                return value.strip()
        display = current_display(self.workspace)
        if display:
            return display.get("page_id")
        return None

    def _page_views(self, page_id: str) -> List[Any]:
        if self.workspace is None or not page_id:
            return []
        try:
            views = list(self.workspace.list_views() or ())
        except Exception:
            return []
        result = []
        for view in views:
            bound = getattr(view, "page_id", None)
            if bound is not None and str(bound) == str(page_id):
                result.append(view)
        result.sort(key=lambda item: 0 if getattr(item, "is_focused", False) else 1)
        return result

    def _provider_snapshot(self, page_id: str) -> Any:
        if self.workspace is None or self.ctx is None:
            return None
        try:
            page = self.workspace.get_page(page_id)
        except Exception:
            return None
        if page is None:
            return None
        page_kind_value = str(getattr(page, "page_kind", "") or "")
        if not page_kind_value:
            return None
        try:
            providers = list(self.ctx.contributions(EXT_PAGE_TYPES) or ())
        except Exception:
            return None
        cancel = _PassiveCancel()
        for provider in providers:
            if str(getattr(provider, "page_kind", "") or "") != page_kind_value:
                continue
            compute = getattr(provider, "compute_render_model", None)
            if not callable(compute):
                continue
            try:
                snapshot = compute(page, self.data, cancel)
            except Exception:
                return None
            if snapshot is not None:
                return snapshot
        return None

    def _snapshot_for_page(self, page_id: str) -> Tuple[Any, Optional[str]]:
        for view in self._page_views(page_id):
            view_id = str(getattr(view, "view_id", "") or "")
            if not view_id:
                continue
            if self.canvas is not None:
                try:
                    snapshot = self.canvas.capture_view_snapshot(view_id)
                except Exception:
                    snapshot = None
                if snapshot is not None:
                    return snapshot, view_id
            provider_snapshot = self._provider_snapshot(page_id)
            if provider_snapshot is not None:
                return provider_snapshot, view_id
            if self.data is not None:
                try:
                    snapshot = self.data.capture_view_data(view_id=view_id, scope="displayed_current")
                except Exception:
                    snapshot = None
                if snapshot is not None:
                    return snapshot, view_id
        provider_snapshot = self._provider_snapshot(page_id)
        if provider_snapshot is not None:
            return provider_snapshot, None
        if self.data is not None:
            try:
                snapshot = self.data.capture_view_data(page_id=page_id, scope="displayed_current")
            except Exception:
                snapshot = None
            if snapshot is not None:
                return snapshot, None
        return None, None

    # ------------------------------------------------------------------ 动态工具目录
    def _live_contributions(self) -> List[AgentToolContribution]:
        if self.ctx is None:
            return []
        try:
            items = list(self.ctx.contributions(EXT_AGENT_TOOLS) or ())
        except Exception:
            return []
        contributions: List[AgentToolContribution] = []
        for item in items:
            if isinstance(item, AgentToolContribution):
                contributions.append(item)
        return contributions

    def _plugin_tools(self) -> Dict[str, AgentToolContribution]:
        return {item.tool_id: item for item in self._live_contributions()}

    def _tool_from_contribution(self, item: AgentToolContribution) -> Tool:
        schema = dict(item.parameters_schema or {})
        if not schema:
            schema = {"type": "object", "properties": {}, "required": []}
        rule = dict(schema)
        rule.setdefault("type", "object")
        # A plugin may declare an opaque JSON object (e.g. effect parameters).
        # Keep explicit property lists strict and bound free-form payloads.
        def normalize(schema):
            schema = dict(schema)
            if schema.get("type") == "object":
                if "properties" in schema:
                    schema["properties"] = {k: normalize(v) for k, v in schema["properties"].items()}
                elif schema.get("additionalProperties", True) is True:
                    schema["free"] = True
            elif schema.get("type") == "array" and isinstance(schema.get("items"), Mapping):
                schema["items"] = normalize(schema["items"])
            return schema

        properties = {k: normalize(v) for k, v in (rule.get("properties") or {}).items()}
        required = tuple(rule.get("required") or ())
        if rule.get("type") == "object" and "properties" not in rule:
            properties = {}
        tool = Tool(
            description=str(item.description_plain or item.title or item.tool_id),
            properties=properties,
            required=required,
            op_class=item.op_class,
        )
        return tool

    def catalog(self) -> Dict[str, Dict[str, Any]]:
        entries: Dict[str, Dict[str, Any]] = {}
        for name, spec in TOOLS.items():
            entries[name] = {"tool": spec, "contribution": None, "source": "builtin", "op_class": spec.op_class or AuthorizationClass.READ}
        for item in self._live_contributions():
            tool = self._tool_from_contribution(item)
            entries[item.tool_id] = {
                "tool": tool,
                "contribution": item,
                "source": "plugin",
                "op_class": item.op_class,
            }
        return entries

    def list_tool_contributions(self) -> List[AgentToolContribution]:
        entries = self.catalog()
        result: List[AgentToolContribution] = []
        for name, entry in entries.items():
            contribution = entry.get("contribution")
            if contribution is not None:
                result.append(contribution)
                continue
            spec: Tool = entry["tool"]
            result.append(
                AgentToolContribution(
                    tool_id=name,
                    title=name,
                    description_plain=spec.description,
                    handler=(lambda payload=None, _name=name: self.execute_tool(_name, dict(payload or {}))),
                    parameters_schema=spec.schema(),
                    op_class=spec.op_class or AuthorizationClass.READ,
                )
            )
        return result

    def catalog_for_mcp(self) -> Dict[str, Dict[str, Any]]:
        entries = self.catalog()
        result: Dict[str, Dict[str, Any]] = {}
        for name, entry in entries.items():
            tool: Tool = entry["tool"]
            description = tool.description
            contribution = entry.get("contribution")
            if contribution is not None:
                description = f"{contribution.title}：{contribution.description_plain}"
            result[name] = {"name": name, "description": description, "inputSchema": tool.schema()}
        return result

    # ------------------------------------------------------------------ 授权裁决
    def set_authorization_level(self, level: Any) -> Dict[str, Any]:
        value = self.auth.set_level(level)
        self._publish("builtin.agent.authorization_changed", {"level": value.value})
        self._refresh_pet()
        return {"ok": True, "level": value.value}

    def risk_banner(self, project_id: str = "") -> Dict[str, Any]:
        return self.auth.risk_banner(project_id)

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        if isinstance(payload, Mapping):
            try:
                self._record_summary_event(topic, payload)
            except Exception:
                pass
        for callback in list(getattr(self, "_runtime_listeners", []) or []):
            try:
                callback(topic, dict(payload) if isinstance(payload, Mapping) else payload)
            except Exception:
                pass
        if self.ctx is None:
            return
        try:
            self.ctx.publish(topic, dict(payload))
        except Exception:
            pass

    def _confirm(self, prompt: Mapping[str, Any]) -> bool:
        callback = self.confirm_callback
        if callback is None:
            return False
        try:
            return bool(callback(dict(prompt)))
        except Exception:
            return False

    def _request_confirmation(self, prompt: Dict[str, Any]) -> bool:
        if self._confirm(prompt):
            return True
        self._pending_confirmations.append(dict(prompt))
        if len(self._pending_confirmations) > 64:
            del self._pending_confirmations[:-64]
        return False

    def pending_confirmations(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._pending_confirmations]

    # ------------------------------------------------------------------ 工具执行
    def execute_tool(self, name: str, args: Optional[Mapping[str, Any]] = None, *,
                     session_id: Optional[str] = None, conflict_override: bool = False,
                     measurement_snapshot: Any = None) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "error_code": "stale_instance", "message": "Agent 插件实例已停用。"}
        args = dict(args) if isinstance(args, Mapping) else {}
        entries = self.catalog()
        entry = entries.get(str(name or ""))
        if entry is None:
            return {"ok": False, "error_code": "unknown_tool", "message": f"未知工具：{name}"}
        spec: Tool = entry["tool"]
        contribution = entry.get("contribution")
        op_class: AuthorizationClass = entry.get("op_class") or AuthorizationClass.READ
        try:
            spec.validate(args)
        except Rejected as exc:
            return exc.receipt()
        session = self._session_or_active(session_id)
        plugin_request = None
        if name == "run_plugin_action" and contribution is None:
            # Resolve once, then authorize the actual action, including its source.
            name, plugin_request, args = args["tool_id"], args["request_id"], dict(args.get("params") or {})
            entry = entries.get(name)
            if not entry or not entry.get("contribution"):
                return failure("not_found", message="插件动作不存在或已停用。")
            contribution, spec, op_class = entry["contribution"], entry["tool"], entry["op_class"]
            try:
                spec.validate(args)
            except Rejected as exc:
                return exc.receipt()
        try:
            self._check_tool_sources(session, name, args)
        except Rejected as exc:
            return exc.receipt()
        self._tool_calls += 1
        self._refresh_pet("working")

        # CHOICE 类交互工具：永不自动替用户决定。
        if spec.interaction or op_class is AuthorizationClass.CHOICE:
            interaction_id = "interaction-" + uuid.uuid4().hex[:12]
            self._interactions[interaction_id] = {
                "interaction_id": interaction_id,
                "tool": name,
                "args": jsonable(args),
                "session_id": session.id if session is not None else "",
                "created": time.time(),
                "resolved": False,
            }
            result = {
                "ok": False,
                "error_code": ErrorCode.CONFIRMATION_REQUIRED.value,
                "requires_user_choice": True,
                "message": "该操作必须由用户本人选择，模型不能替用户拍板。",
                "interaction_id": interaction_id,
            }
            self._record_tool_call(session, name, args, result)
            return result

        # INSTALL / REPLACE_CORE_PROVIDER：任何档位都强制界面点击，模型永不可自批。
        if op_class in (AuthorizationClass.INSTALL, AuthorizationClass.REPLACE_CORE_PROVIDER):
            result = {
                "ok": False,
                "error_code": ErrorCode.CONFIRMATION_REQUIRED.value,
                "requires_ui_confirm": True,
                "message": "安装插件或在设置中切换核心服务提供者只能由用户在界面上显式确认，模型不能执行。",
            }
            self._record_tool_call(session, name, args, result)
            return result

        # 只有内置 load_project / reload_project 由工程服务内部按「静态检查 + 离屏自测摘要」裁决。
        # 任何经 agent.tools 贡献的工具（包括声明 FIRST_LOAD / RELOAD 的插件工具）都走统一授权门，
        # 不得因 op_class 跳过询问或自测门槛。
        builtin_project_gate = (
            contribution is None
            and entry.get("source") == "builtin"
            and name in BUILTIN_PROJECT_GATE_TOOLS
        )
        if not builtin_project_gate:
            decision = self.auth.decide(op_class)
            if not decision.allowed:
                prompt = {
                    "kind": "tool_confirm",
                    "op_class": getattr(op_class, "value", str(op_class)),
                    "tool": name,
                    "level": self.auth.level_value(),
                    "decision": decision.to_dict(),
                    "message": decision.message,
                }
                # auto/always 下 FIRST_LOAD/RELOAD 缺少匹配的自测证据时是 selftest_required，
                # 不能靠一次界面确认绕过自测门槛；只有纯 ask 裁决才进入用户确认。
                requires_ui_confirm = (
                    decision.decision is AuthorizationDecision.ASK
                    and not decision.selftest_required
                )
                confirmed = False
                if requires_ui_confirm:
                    confirmed = self._request_confirmation(prompt)
                if not confirmed:
                    result = {
                        "ok": False,
                        "error_code": decision.code,
                        "message": decision.message,
                        "decision": decision.to_dict(),
                        "requires_ui_confirm": requires_ui_confirm,
                    }
                    self._record_tool_call(session, name, args, result)
                    return result

        conflict = self._conflict_gate(session, name, args, force=bool(conflict_override))
        if conflict is not None:
            self._record_tool_call(session, name, args, conflict)
            self._refresh_pet()
            return conflict

        try:
            if contribution is not None:
                def invoke():
                    call_args = dict(args)
                    if name == "builtin.crop_selection:add_selection":
                        if "bounds" not in call_args and "batch_bounds" not in call_args:
                            return failure(
                                "invalid_arguments",
                                reason="missing_bounds",
                                field="bounds",
                                expected="显式提供 bounds 或 batch_bounds；三维页须提供 6 边界或显式 full_axes=['E']",
                                next_action="请提供明确边界坐标，禁止空参数创建默认框。",
                                executed=False,
                            )
                        call_args["allow_default"] = False
                        if "batch_bounds" in call_args:
                            if not all(call_args.get(k) for k in ("revision", "view_id", "page_id")):
                                return failure("invalid_arguments", message="批量框选需要 view_id、page_id、revision。", executed=False)
                            operations._check_revision(call_args["revision"], self.page_revision(str(call_args["page_id"])))
                        elif call_args.get("revision"):
                            target_pid = str(call_args.get("page_id") or self.target_page_id(call_args, session) or "")
                            if target_pid:
                                operations._check_revision(call_args["revision"], self.page_revision(target_pid))
                    elif name == "builtin.crop_selection:commit_draft_selections":
                        if not all(call_args.get(k) for k in ("revision", "view_id", "page_id")):
                            return failure("invalid_arguments", message="提交临时选区需要 view_id、page_id、revision。", executed=False)
                        operations._check_revision(call_args["revision"], self.page_revision(str(call_args["page_id"])))
                    return self._run_contribution(contribution, call_args)

                if plugin_request and op_class != AuthorizationClass.READ:
                    key = f"plugin:{session.id if session else ''}:{plugin_request}"
                    result = operations._idempotent(self, key, {"tool": name, "params": args}, invoke)
                else:
                    result = invoke()
            else:
                handler = getattr(self, "_tool_" + name, None)
                if handler is None:
                    result = failure("unknown_tool", message=f"工具 {name} 未实现。")
                elif name == "measure" and measurement_snapshot is not None:
                    result = operations.measure(self, session, args, captured=measurement_snapshot)
                else:
                    result = handler(args, session)
        except Rejected as exc:
            result = exc.receipt()
        except Exception as exc:  # noqa: BLE001 - 工具执行错误转为结构化失败回执
            self._last_error = str(exc)[:300]
            result = {"ok": False, "error_code": "action_failed", "message": f"工具执行失败：{exc}"[:300]}
        result = self._normalize_result(result)
        self._after_tool(session, name, args, result)
        self._record_tool_call(session, name, args, result)
        self._refresh_pet()
        return result

    def _normalize_result(self, result: Any) -> Dict[str, Any]:
        payload = _receipt_dict(result)
        if "ok" not in payload:
            payload["ok"] = not bool(payload.get("error_code"))
        if not payload.get("ok") and not payload.get("error_code"):
            payload["error_code"] = str(payload.get("code") or "action_failed")
        try:
            return dict(jsonable(payload))
        except Exception:
            return {"ok": bool(payload.get("ok")), "error_code": str(payload.get("error_code") or "")}

    def _record_tool_call(self, session: Optional[Session], name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if session is None or getattr(self, "_suppress_tool_record", False):
            return
        try:
            summary = str(result.get("message") or "")
            entry = tool_entry(name, dict(args), dict(result), summary=summary, time=time.time())
            session.entries.append(entry)
            if len(session.entries) > 4000:
                del session.entries[: len(session.entries) - 4000]
            session.updated = time.time()
        except Exception:
            pass

    def execute_tool_calls(self, calls: Sequence[Mapping[str, Any]], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Atomic batch admission (same rules as old recovery.admit) then sequential execution."""
        tools = {name: entry["tool"] for name, entry in self.catalog().items()}
        try:
            clean, pending, errors = admit([dict(call) for call in calls], tools)
        except Rejected as exc:
            return {"ok": False, "error_code": exc.code, "results": [], **exc.details}
        results = []
        for call_id, name, args in pending:
            if call_id in errors:
                results.append({"call_id": call_id, "name": name, **errors[call_id]})
                continue
            outcome = self.execute_tool(name, args, session_id=session_id)
            results.append({"call_id": call_id, "name": name, **outcome})
        return {"ok": True, "results": results, "clean_calls": clean}

    def resolve_interaction(self, interaction_id: str, answer: Any) -> Dict[str, Any]:
        record = self._interactions.get(str(interaction_id))
        if record is None:
            return failure("not_found", message="找不到待处理的交互。")
        record["resolved"] = True
        record["answer"] = jsonable(answer)
        return {"ok": True, "interaction_id": interaction_id, "tool": record["tool"], "answer": record["answer"]}

    def pending_interactions(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._interactions.values() if not item.get("resolved")]

    def _run_contribution(self, contribution: AgentToolContribution, args: Mapping[str, Any]) -> Dict[str, Any]:
        if contribution.handler is not None:
            try:
                returned = contribution.handler(dict(args))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
            return self._normalize_result(returned)
        if contribution.command_id and self.shell is not None:
            try:
                receipt = self.shell.execute_command(contribution.command_id, **dict(args))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
            payload = _receipt_dict(receipt)
            inner = getattr(receipt, "result", None)
            if inner is not None:
                result = payload["result"] = _receipt_dict(inner)
                if payload.get("ok") and result.get("ok") is False:
                    payload.update(ok=False, code=result.get("code") or "action_failed",
                                   error_code=result.get("error_code") or result.get("code")
                                   or "action_failed", message=result.get("message", ""))
            payload["command_id"] = contribution.command_id
            return payload
        return {"ok": False, "error_code": "input_unavailable", "message": "该工具没有可执行的 handler 或外壳命令。"}

    # ------------------------------------------------------------------ 冲突协调
    def _conflict_gate(self, session: Optional[Session], name: str, args: Mapping[str, Any],
                       *, force: bool = False) -> Optional[Dict[str, Any]]:
        if session is None or force:
            return None
        effect = ""
        shared_key = ""
        payload: Any = None
        auto_name = False
        if name == "manage_view":
            action = str(args.get("action") or "")
            effect = EFFECT_VIEW if action not in ("rename", "delete_page") else EFFECT_DISPLAY
        elif name == "operate_control":
            control_id = str(args.get("control_id") or "")
            key = control_id[len("param:"):] if control_id.startswith("param:") else control_id
            lowered = key.lower()
            if any(token in lowered for token in ("denoise", "去噪", "background", "enhance")):
                effect = EFFECT_DATA
                binding = self.session_binding(session) or current_display(self.workspace)
                source_id = str(args.get("source_id") or getattr(binding, "source_id", "") or "")
                page_id = str(args.get("page_id") or getattr(binding, "page_id", "") or "")
                shared_key = source_id + "|" + page_id
                payload = {"control_id": control_id, "value": args.get("value")}
            elif (lowered in ("rotation_deg", "e_flipped", "z_rotated")
                  or lowered.startswith(("colormap", "display", "camera", "color", "levels"))):
                binding = self.session_binding(session) or current_display(self.workspace)
                page_id = str(args.get("page_id") or getattr(binding, "page_id", "") or "")
                if page_id:
                    effect = EFFECT_DISPLAY
                    payload = {"control_id": control_id, "value": args.get("value")}
        elif name == "create_result":
            effect = EFFECT_CREATE
        elif name in ("write_project_file", "delete_project_file"):
            effect = EFFECT_PLUGIN_PROJECT
            shared_key = str(args.get("project_id") or "")
        elif name in ("load_project", "reload_project", "rollback_project"):
            effect = EFFECT_PLUGIN_TRIAL
            shared_key = str(args.get("project_id") or "")
        elif name in ("export_1d", "export_map"):
            effect = EFFECT_EXPORT
            shared_key = str(args.get("filename") or "")
            payload = shared_key
            auto_name = True
        elif name in ("commit_result", "run_selection_edc"):
            if name == "commit_result" or bool(args.get("register")):
                effect = EFFECT_CREATE
        elif name == "run_plugin_action" or ":" in name or name.startswith("builtin."):
            target_tool_id = str(args.get("tool_id") or "") if name == "run_plugin_action" else name
            target_params = args.get("params") if name == "run_plugin_action" and isinstance(args.get("params"), Mapping) else args
            target_contrib = self._plugin_tools().get(target_tool_id)
            if target_contrib is not None and target_contrib.op_class != AuthorizationClass.READ:
                if target_tool_id.startswith(("builtin.denoise.", "builtin.calibration:", "builtin.local_enhancement:")):
                    effect = EFFECT_DATA
                    binding_tmp = self.session_binding(session) or current_display(self.workspace)
                    source_id = str(target_params.get("source_id") or getattr(binding_tmp, "source_id", "") or "")
                    page_id_tmp = str(target_params.get("page_id") or getattr(binding_tmp, "page_id", "") or "")
                    shared_key = source_id + "|" + page_id_tmp
                    payload = {"tool_id": target_tool_id, "params": dict(target_params)}
                elif target_tool_id.startswith(("builtin.crop_selection:", "builtin.display_controls:")):
                    effect = EFFECT_DISPLAY
                    payload = {"tool_id": target_tool_id, "params": dict(target_params)}
                elif target_tool_id.startswith(("builtin.slicing:", "builtin.spectral_analysis:")):
                    effect = EFFECT_CREATE
                elif target_contrib.op_class == AuthorizationClass.EXPORT:
                    effect = EFFECT_EXPORT
                    shared_key = str(target_params.get("target_path") or target_params.get("path") or "")
                    payload = shared_key
        if not effect:
            return None
        binding = self.session_binding(session) or current_display(self.workspace)
        task_id = str((session.task or {}).get("id") if isinstance(session.task, Mapping) else session.id)
        self.conflicts.ensure_task(session.id, task_id, binding)
        op = Operation(
            session_id=session.id,
            task_id=task_id,
            effect=effect,
            source_id=str(getattr(binding, "source_id", "") or ""),
            page_id=str(args.get("page_id") or getattr(binding, "page_id", "") or ""),
            shared_key=shared_key,
            payload=payload,
            auto_name=auto_name,
        )
        try:
            decision = self.conflicts.decide(op)
        except Exception:
            return None
        if decision.action == ACTION_ALLOW:
            return None
        if decision.action == ACTION_RENAME and name in ("export_1d", "export_map") and decision.new_name:
            # 自动改名：只改当前调用工作副本里的文件名，绝不覆盖已有文件。
            try:
                args["filename"] = Path(decision.new_name).name
            except Exception:
                pass
            return None
        if decision.action in (ACTION_PAUSE_ASK, ACTION_ASK, ACTION_FORK_DRAFT):
            if decision.action == ACTION_ASK and decision.reason in ("task_stopped", "session_closed"):
                code = "task_stopped" if decision.reason == "task_stopped" else "session_closed"
                return {
                    "ok": False,
                    "error_code": code,
                    "executed": False,
                    "reason": decision.reason,
                    "action": decision.action,
                    "conflict_action": decision.action,
                    "conflict_reason": decision.reason,
                    "message": decision.message or "这一步不会执行。",
                    "next_action": decision.next_action or "停止这次操作，不要改动任何内容。",
                }
            return {
                "ok": False,
                "error_code": "conflict_hold",
                "action": decision.action,
                "conflict_action": decision.action,
                "conflict_reason": decision.reason,
                "reason": decision.reason,
                "executed": False,
                "requires_user": True,
                "message": decision.message or "这一步与其他会话有冲突，需要你确认。",
                "hint": decision.message or "",
                "next_action": decision.next_action or "",
            }
        if str(decision.action) == "fork" and name in ("manage_view", "operate_control"):
            page_id_value = str(args.get("page_id") or getattr(binding, "page_id", "") or "")
            workspace = self.workspace
            if page_id_value and workspace is not None:
                try:
                    receipt = workspace.duplicate_page(page_id_value, open_view=False, activate=False,
                                                       title=None)
                    payload = _receipt_dict(receipt)
                    if payload.get("ok") and payload.get("page_id"):
                        args["page_id"] = str(payload.get("page_id"))
                        self._conflict_fork_notices.append({
                            "session_id": session.id,
                            "from_page_id": page_id_value,
                            "to_page_id": str(payload.get("page_id")),
                            "message": decision.message,
                        })
                        return None
                except Exception:
                    pass
            return {
                "ok": False,
                "error_code": "conflict_hold",
                "action": ACTION_PAUSE_ASK,
                "conflict_action": ACTION_PAUSE_ASK,
                "conflict_reason": decision.reason,
                "reason": decision.reason,
                "executed": False,
                "requires_user": True,
                "message": decision.message or "这次显示调整需要先生成独立页面。",
                "next_action": decision.next_action or "",
            }
        return None

    def conflict_block(self, session_id: Optional[str], name: str, args: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Re-evaluate a waiting conflict call without executing it."""
        session = self._session_or_active(session_id)
        if session is None:
            return None
        return self._conflict_gate(session, name, dict(args or {}))

    def conflict_fork_notices(self) -> List[Dict[str, Any]]:
        notices = list(self._conflict_fork_notices)
        self._conflict_fork_notices = []
        return notices

    def note_display_state(self, page_id: str, payload: Any = None, *, session_id: str = "") -> None:
        try:
            from .recovery import fingerprint

            digest = fingerprint(payload) if payload is not None else ""
            self.conflicts.note_display_state(page_id, digest, session_id or "user")
        except Exception:
            pass

    def _after_tool(self, session: Optional[Session], name: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        if not result.get("ok") or session is None:
            return
        if name == "manage_view" and args.get("page_id"):
            self.note_display_state(str(args.get("page_id")), dict(args), session_id=session.id)
        if name in ("write_project_file", "delete_project_file", "test_plugin_interaction", "test_project"):
            try:
                self.sessions_store.save(session)
            except Exception:
                pass
        if result.get("banner"):
            self._refresh_pet()

    # ------------------------------------------------------------------ 工具实现
    def _tool_observe_plot(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.observe_plot(self, session, args)

    def prepare_measurement(self, session_id, args):
        """Pin displayed data on the UI thread before handing numerical work to a job."""
        session = self._session_or_active(session_id)
        if not self.auth.decide(AuthorizationClass.READ).allowed:
            return None
        self._check_tool_sources(session, "measure", args)
        _, _, page_id, revision = operations._target(self, session, args)
        operations._check_revision(args.get("revision"), revision)
        args.update(page_id=page_id, revision=revision)
        return operations._snapshot(self, page_id)

    def _tool_measure(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.measure(self, session, args)

    def _tool_preview(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.preview(self, session, args)

    def _tool_commit_result(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.commit_result(self, session, args)

    def _tool_inspect_controls(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.inspect_controls(self, session, args)

    def _tool_operate_control(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.operate_control(self, session, args)

    def _tool_run_selection_edc(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.run_selection_edc(self, session, args)

    def _tool_get_workspace(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        if self.workspace is None:
            return failure("input_unavailable", message="工作区服务不可用。")
        def selected(item):
            return self.source_selected(session, getattr(item, "source_id", None))

        sources = [_record(item) for item in (self.workspace.list_sources() or ()) if selected(item)]
        pages = [_record(item) for item in (self.workspace.list_pages() or ()) if selected(item)]
        views = [_record(item) for item in (self.workspace.list_views() or ()) if selected(item)]
        active_view = self.workspace.active_view()
        active_page = self.workspace.active_page()
        return {
            "ok": True,
            "sources": sources,
            "pages": pages,
            "views": views,
            "active_view": _record(active_view) if selected(active_view) else None,
            "active_page": _record(active_page) if selected(active_page) else None,
            "view_count": len(views),
            "empty_view_count": sum(1 for item in views if str(item.get("view_state")) in ("empty", "ViewState.EMPTY")),
        }

    def _tool_describe_page(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        if self.workspace is None:
            return failure("input_unavailable", message="工作区服务不可用。")
        page_id = self.target_page_id(args, session)
        if not page_id:
            return failure("page_not_found", message="没有可描述的页面。")
        page = self.workspace.get_page(page_id)
        if page is None:
            return failure("page_not_found", message=f"找不到页面 {page_id}。")
        page_views = self._page_views(page_id)
        views = [_record(view) for view in page_views]
        snapshot, view_id = self._snapshot_for_page(page_id)
        if not view_id and page_views:
            view_id = str(getattr(page_views[0], "view_id", "") or "")
        live = self._live_page_state(page_id, snapshot=snapshot, view_id=view_id)
        info = _snapshot_brief(live["snapshot"])
        if live["view_id"] and not info.get("available"):
            info["view_id"] = live["view_id"]
        available_actions = sorted(self._plugin_tools().keys())
        result = {
            "ok": True,
            "page": _record(page),
            "page_id": page_id,
            "source_id": str(getattr(page, "source_id", "") or ""),
            "kind": str(getattr(page, "page_kind", "") or ""),
            "views": views,
            "snapshot": info,
            "selections": live["selections"],
            "selection_ids": live["selection_ids"],
            "selection_revision": live["selection_revision"],
            "available_actions": available_actions,
            "revision": live["revision"],
            "bound_target": session.target if session is not None else None,
        }
        if live["frame_indices"]:
            result["frame_indices"] = live["frame_indices"]
        return result

    def _tool_manage_view(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        workspace = self.workspace
        if workspace is None:
            return failure("input_unavailable", message="工作区服务不可用。")
        action = str(args.get("action") or "")
        page_id = self.target_page_id(args, session)
        view_id = str(args.get("view_id") or "")
        if not view_id:
            try:
                active_view = workspace.active_view()
                view_id = str(getattr(active_view, "view_id", "") or "")
            except Exception:
                view_id = ""
        activate = bool(args.get("activate", True))

        def _call(fn: Any, *call_args: Any, **kwargs: Any) -> Dict[str, Any]:
            try:
                return _receipt_dict(fn(*call_args, **kwargs))
            except Exception as exc:  # noqa: BLE001
                return failure("action_failed", message=str(exc)[:300])

        if action == "new_blank":
            return _call(workspace.open_empty_view, activate=activate)
        if action == "duplicate":
            if not page_id:
                return failure("no_source_page", message="当前没有可复制的页面。")
            return _call(
                workspace.duplicate_page,
                page_id,
                open_view=bool(args.get("open_view", True)),
                activate=activate,
                title=args.get("title") or None,
                fail_on_view_limit=bool(args.get("fail_on_view_limit", False)),
            )
        if action in ("new", "open"):
            if not page_id:
                return failure("no_source_page", message="当前没有可打开的页面。")
            return _call(workspace.open_page_in_new_view, page_id, activate=activate)
        if action == "bind":
            if not view_id:
                return failure("view_not_found", message="缺少目标视图。")
            if not page_id:
                return failure("page_not_found", message="缺少要绑定的页面。")
            return _call(workspace.attach_page_to_view, view_id, page_id, activate=activate)
        if action == "activate_page":
            if not page_id:
                return failure("page_not_found")
            return _call(workspace.activate_page, page_id)
        if action == "activate_view":
            if not view_id:
                return failure("view_not_found")
            return _call(workspace.activate_view, view_id)
        if action == "switch_source":
            source_id = str(args.get("source_id") or "").strip()
            if not source_id:
                return failure("source_not_found", message="缺少 source_id。")
            return _call(workspace.switch_source, source_id)
        if action == "close":
            if not view_id:
                return failure("view_not_found")
            return _call(workspace.close_view, view_id)
        if action == "swap":
            view_a = view_id
            view_b = str(args.get("other_view_id") or "")
            if not view_b and args.get("other_page_id"):
                other_views = self._page_views(str(args.get("other_page_id")))
                if other_views:
                    view_b = str(getattr(other_views[0], "view_id", "") or "")
            if not view_a or not view_b:
                return failure("view_not_found", message="交换视图需要两个视图 ID。")
            return _call(workspace.swap_views, view_a, view_b)
        if action in ("zoom", "unzoom"):
            if not view_id:
                return failure("view_not_found")
            return _call(workspace.set_view_zoomed, view_id, action == "zoom")
        if action == "rename":
            if not page_id:
                return failure("page_not_found")
            title = str(args.get("title") or "").strip()
            if not title:
                return failure("invalid_params", message="重命名需要非空标题。")
            return _call(workspace.rename_page, page_id, title)
        if action == "delete_page":
            if not page_id:
                return failure("page_not_found")
            return _call(workspace.delete_page, page_id)
        if action == "refresh":
            if self.canvas is None or not view_id:
                return failure("surface_unavailable", message="没有可刷新的视图。")
            try:
                self.canvas.refresh_view(view_id)
            except Exception as exc:  # noqa: BLE001
                return failure("action_failed", message=str(exc)[:300])
            return {"ok": True, "code": "ok", "message": "已请求画布重绘。", "view_id": view_id}
        return failure("invalid_arguments", field="action", message=f"未知视图操作：{action}")

    def _tool_create_result(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        if self.workspace is None:
            return failure("input_unavailable", message="工作区服务不可用。")
        page_kind = str(args.get("page_kind") or "").strip()
        if not page_kind:
            return failure("invalid_arguments", field="page_kind")
        registered = self._registered_page_kinds()
        if registered and page_kind not in registered:
            return failure("unsupported_page_kind", message=f"页型未注册：{page_kind}", registered=registered)
        source_id = args.get("source_id")
        parent_page_id = args.get("parent_page_id")
        params = dict(args.get("params") or {})
        try:
            receipt = self.workspace.create_page(
                page_kind,
                source_id=str(source_id) if source_id else None,
                parent_page_id=str(parent_page_id) if parent_page_id else None,
                params=params,
                title=str(args.get("title") or ""),
                open_view=bool(args.get("open_view", False)),
                activate=bool(args.get("activate", False)),
                target_view_id=str(args.get("target_view_id")) if args.get("target_view_id") else None,
            )
        except Exception as exc:  # noqa: BLE001
            return failure("action_failed", message=str(exc)[:300])
        payload = _receipt_dict(receipt)
        if payload.get("ok") and payload.get("page_id") and session is not None:
            if payload.get("source_id"):
                session.target = session.target or None
        return payload

    def _registered_page_kinds(self) -> List[str]:
        if self.ctx is None:
            return []
        try:
            providers = list(self.ctx.contributions(EXT_PAGE_TYPES) or ())
        except Exception:
            return []
        kinds = []
        for provider in providers:
            kind = getattr(provider, "page_kind", None)
            if isinstance(kind, str) and kind.strip():
                kinds.append(kind.strip())
        return sorted(set(kinds))

    def _tool_list_page_types(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        kinds = self._registered_page_kinds()
        providers = []
        if self.ctx is not None:
            try:
                for provider in self.ctx.contributions(EXT_PAGE_TYPES) or ():
                    providers.append({
                        "page_kind": str(getattr(provider, "page_kind", "") or ""),
                        "display_name": str(getattr(provider, "display_name", "") or ""),
                        "requires_source": bool(getattr(provider, "requires_source", True)),
                        "surface_kind": str(getattr(provider, "surface_kind", "") or ""),
                        "export_formats": list(getattr(provider, "export_formats", ()) or ()),
                        "is_missing_plugin_placeholder": bool(getattr(provider, "is_missing_plugin_placeholder", False)),
                    })
            except Exception:
                providers = []
        return {"ok": True, "page_kinds": kinds, "providers": providers}

    def _export_target(self, args: Mapping[str, Any]) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
        if self.export_dir is None:
            return None, {
                "ok": False,
                "error_code": ErrorCode.NOT_AUTHORIZED.value,
                "message": "尚未授权导出目录，不能写出文件。",
            }
        filename = str(args.get("filename") or "").strip()
        if not filename or os.path.basename(filename) != filename or any(sep in filename for sep in ("/", "\\")):
            return None, {"ok": False, "error_code": "invalid_arguments", "field": "filename",
                          "message": "filename 必须是简单文件名，不能包含目录。"}
        base = self.export_dir.resolve()
        target = (self.export_dir / filename).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None, {"ok": False, "error_code": ErrorCode.NOT_AUTHORIZED.value,
                          "message": "目标路径超出已授权导出目录。"}
        if target.exists():
            return None, {"ok": False, "error_code": ErrorCode.FILE_EXISTS.value,
                          "message": f"目标文件已存在，不覆盖：{target.name}", "path": str(target)}
        return target, None

    def _do_export(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        if self.export is None:
            return failure("input_unavailable", message="导出服务不可用。")
        page_id = self.target_page_id(args, session)
        if not page_id:
            return failure("page_not_found", message="没有要导出的页面。")
        target, problem = self._export_target(args)
        if problem is not None:
            return problem
        fmt = str(args.get("fmt") or "").strip()
        try:
            formats = list(self.export.list_formats(page_id) or ())
        except Exception:
            formats = []
        try:
            receipt = self.export.export_page(page_id, fmt, str(target), overwrite=False)
        except Exception as exc:  # noqa: BLE001
            return failure("action_failed", message=str(exc)[:300])
        payload = _receipt_dict(receipt)
        payload["path"] = str(target)
        payload["format"] = fmt
        if not payload.get("ok") and formats:
            payload.setdefault("supported_formats", formats)
        return payload

    def _tool_export_1d(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self._do_export(args, session)

    def _tool_export_map(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self._do_export(args, session)

    def _tool_list_plugin_actions(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        items = []
        for item in self._live_contributions():
            try:
                items.append(item.to_dict())
            except Exception:
                continue
        return {"ok": True, "tools": items, "count": len(items)}

    def _tool_describe_plugin_action(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        tool_id = str(args.get("tool_id") or "").strip()
        for item in self._live_contributions():
            if item.tool_id == tool_id:
                return {"ok": True, "tool": item.to_dict()}
        if tool_id in TOOLS:
            spec = TOOLS[tool_id]
            return {
                "ok": True,
                "tool": {
                    "tool_id": tool_id,
                    "title": tool_id,
                    "description_plain": spec.description,
                    "parameters_schema": spec.schema(),
                    "op_class": (spec.op_class or AuthorizationClass.READ).value,
                    "interaction": bool(spec.interaction),
                },
            }
        return failure("not_found", message=f"找不到工具 {tool_id}。")

    def _tool_inspect_plugin_contracts(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        text = contracts_introspection.inspect_plugin_contracts(str(args.get("topic") or ""))
        return {"ok": True, "text": text}

    def _tool_query_plugin_api(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        topic = str(args.get("section") or args.get("query") or "")
        text = contracts_introspection.inspect_plugin_contracts(topic.strip())
        return {"ok": True, "text": text}

    def installed_project_versions(self, project_ids: Iterable[str]) -> Dict[str, str]:
        """只在刷新作品列表、创建或恢复工程卡片时批量查询一次。"""
        ids = tuple(dict.fromkeys(pid for pid in project_ids if pid))
        if not ids or self.shell is None:
            return {}
        try:
            reply = self.shell.execute_command("builtin.shell:project_versions", project_ids=ids)
            if reply.ok and isinstance(reply.result, Mapping):
                return dict(reply.result)
        except (AttributeError, RuntimeError):
            pass
        return {}

    def test_plugin_interaction(self, project_id: str, *, timeout: float = 45.0) -> SelfTestReport:
        return self.projects.run_selftest(str(project_id), timeout=timeout)

    def inspect_contracts(self, topic: str = "") -> str:
        return contracts_introspection.inspect_plugin_contracts(topic)

    def _tool_test_plugin_interaction(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        pid = str(args.get("project_id") or "").strip()
        if not pid:
            return failure("invalid_arguments", field="project_id")
        timeout = float(args.get("timeout", 45.0) or 45.0)
        report = self.projects.run_selftest(pid, timeout=timeout)
        payload = report.to_dict()
        payload["ok"] = bool(report.passed)
        payload["error_code"] = "" if report.passed else ErrorCode.SELFTEST_FAILED.value
        return payload

    def _tool_test_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.test_project(str(args.get("project_id") or ""),
                                          timeout=float(args.get("timeout", 45.0) or 45.0))

    def _tool_list_projects(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.list_projects()

    def _tool_find_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.find_project(str(args.get("name") or ""))

    def _tool_read_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.read_file(str(args.get("project_id") or ""), str(args.get("path") or ""))

    def _tool_write_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.write_file(
            str(args.get("project_id") or ""),
            str(args.get("path") or ""),
            str(args.get("content") or ""),
            str(args.get("baseline") or ""),
            fix_of=str(args.get("fix_of") or ""),
            request_id=str(args.get("request_id") or ""),
        )

    def _tool_delete_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.delete_file(
            str(args.get("project_id") or ""),
            str(args.get("path") or ""),
            str(args.get("baseline") or ""),
            request_id=str(args.get("request_id") or ""),
        )

    def _tool_diff_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.diff(str(args.get("project_id") or ""), args.get("path") or None)

    def _tool_check_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.check(str(args.get("project_id") or ""))

    def _tool_load_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.load_project(
            str(args.get("project_id") or ""),
            str(args.get("confirmed_content_sha256") or ""),
            confirm_callback=self._confirm,
        )

    def _tool_reload_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.reload_project(
            str(args.get("project_id") or ""),
            str(args.get("confirmed_content_sha256") or ""),
            confirm_callback=self._confirm,
        )

    def _tool_rollback_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.rollback_project(str(args.get("project_id") or ""))

    def rollback_last_trial(self) -> Dict[str, Any]:
        gates = self.auth.snapshot().get("gates") or {}
        target_id = ""
        for key in reversed(list(gates.keys())):
            if gates[key].get("loaded") or gates[key].get("rollback_available"):
                target_id = key
                break
        if not target_id:
            return failure("not_found", message="当前没有可回滚的试用插件。")
        return self.projects.rollback_project(target_id)

    def _resolve_oneshot_input(self, spec: Mapping[str, Any], session: Optional[Session] = None) -> Mapping[str, Any]:
        self._check_tool_sources(session, "oneshot_input", spec)
        one_kind = str(spec.get("kind") or "")
        page_id = spec.get("page_id")
        source_id = spec.get("source_id")
        snapshot: Any = None
        if not page_id and not source_id:
            page_id = self.target_page_id(spec, session)
        if page_id:
            snapshot, _view_id = self._snapshot_for_page(str(page_id))
        elif source_id and self.workspace is not None:
            for view in self.workspace.list_views() or ():
                if str(getattr(view, "source_id", "") or "") == str(source_id):
                    view_id = str(getattr(view, "view_id", "") or "")
                    if not view_id:
                        continue
                    if self.canvas is not None:
                        try:
                            snapshot = self.canvas.capture_view_snapshot(view_id)
                        except Exception:
                            snapshot = None
                        if snapshot is not None and str(getattr(snapshot, "source_id", "") or "") == str(source_id):
                            break
                        snapshot = None
        if snapshot is None:
            raise Rejected("input_unavailable", name=spec.get("name"), message="无法取得输入数据快照。")
        array = np.array(getattr(snapshot, "array", np.asarray([])), dtype=np.float64, copy=True)
        axes = []
        for axis in getattr(snapshot, "axes", ()) or ():
            values = np.asarray(getattr(axis, "values", np.asarray([])), dtype=np.float64)
            axes.append({
                "role": str(getattr(axis, "role", "") or getattr(axis, "label", "") or ""),
                "label": str(getattr(axis, "label", "") or ""),
                "unit": str(getattr(axis, "unit", "") or ""),
                "values": values,
                "indices": np.arange(values.size, dtype=np.int64),
            })
        scan = getattr(snapshot, "scan", None)
        if scan is not None and array.ndim == 4:
            values = np.asarray(getattr(scan, "values", np.asarray([])), dtype=np.float64)
            axes.append({
                "role": "T",
                "label": str(getattr(scan, "label", "") or "T"),
                "unit": str(getattr(scan, "unit", "") or ""),
                "values": values,
                "indices": np.arange(values.size, dtype=np.int64),
            })
        ranges = spec.get("ranges")
        if isinstance(ranges, Mapping):
            for position, axis in enumerate(list(axes)):
                bounds = ranges.get(axis["role"])
                if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
                    continue
                low, high = float(bounds[0]), float(bounds[1])
                lo, hi = min(low, high), max(low, high)
                values = axis["values"]
                mask = (values >= lo) & (values <= hi)
                keep = np.nonzero(mask)[0]
                if keep.size == 0:
                    raise Rejected("input_unavailable", name=spec.get("name"), reason="empty_range")
                if keep.size != values.size:
                    array = np.take(array, keep, axis=position)
                    axis["values"] = values[keep]
                    axis["indices"] = axis["indices"][keep]
        expected_rank = expected_rank_for(one_kind)
        if expected_rank is not None and array.ndim != expected_rank:
            raise Rejected("input_unavailable", name=spec.get("name"),
                           reason="rank_mismatch", expected_rank=expected_rank, actual_rank=int(array.ndim))
        return {"data": array, "axes": axes}

    def _tool_run_oneshot_code(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return run_oneshot(
            dict(args),
            resolve_inputs=lambda spec: self._resolve_oneshot_input(spec, session),
            runner_factory=self.oneshot_runner_factory,
            timeout=self.oneshot_timeout,
            export_dir=self.export_dir,
        )

    def _tool_task_status(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        job = self.jobs.get(str(args.get("task_id") or ""))
        if job is None:
            return failure("not_found", message="找不到任务。")
        return {"ok": True, "task": job.snapshot()}

    def _tool_task_stop(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        job = self.jobs.get(str(args.get("task_id") or ""))
        if job is None:
            return failure("not_found", message="找不到任务。")
        stopped = self.jobs.cancel(job.id)
        return {"ok": True, "task_id": job.id, "stopped": bool(stopped), "state": job.state}

    # ------------------------------------------------------------------ 界面/状态
    def waiting_sessions(self) -> List[Dict[str, Any]]:
        items = []
        for summary in self._session_summaries.values():
            if summary.get("state") in (
                    "waiting_permission", "waiting_question", "waiting_plan"):
                items.append(dict(summary))
        return items

    def waiting_session_count(self) -> int:
        return len(self.waiting_sessions())

    def close_panel(self) -> None:
        panel, self._panel = self._panel, None
        if panel is not None:
            try:
                panel.close()
            except Exception:
                pass

    def mcp_status(self) -> Dict[str, Any]:
        bridge = self.mcp_bridge
        target = str(getattr(bridge, "name", "") or "") if bridge is not None else ""
        clients = []
        for session_id, grants in self._mcp_pairs.items():
            for grant in grants or ():
                try:
                    name = str(getattr(grant, "client", "") or getattr(grant, "client_name", "") or "")
                except Exception:
                    name = ""
                if name:
                    clients.append({"session_id": session_id, "client": name})
        config = ""
        if target:
            config = json.dumps(
                {"mcpServers": {"bandscope": {"command": "python", "args": ["start.py", "--agent-mcp", target]}}},
                ensure_ascii=False, indent=2,
            )
        return {
            "enabled": bridge is not None,
            "target": target,
            "clients": clients,
            "config": config,
        }

    def open_settings_page(self, page_id: str = "builtin.agent:settings") -> bool:
        """从对话窗跳转到统一设置页（Agent 页）。"""
        shell = self.shell
        if shell is None or not callable(getattr(shell, "open_settings", None)):
            shell = None
            if self.ctx is not None:
                try:
                    shell = self.ctx.get_service(CORE_SHELL, required=False)
                except Exception:
                    shell = None
        opener = getattr(shell, "open_settings", None)
        if not callable(opener):
            return False
        try:
            opener(page_id)
            return True
        except Exception:
            return False

    def register_host_widget(self, widget: Any) -> None:
        """登记宿主窗口内的随附控件（顶栏按钮/状态灯），用于解析顶层主窗口作为 Agent 对话框的 owner。"""
        if widget is None:
            return
        widgets = getattr(self, "_host_widgets", None)
        if widgets is None:
            widgets = []
            self._host_widgets = widgets
        if widget not in widgets:
            widgets.append(widget)

    def _resolve_host_window(self, parent: Any = None) -> Any:
        try:
            from PyQt5 import QtCore, QtWidgets
        except Exception:
            return None

        def _valid_owner(candidate: Any) -> Any:
            if not isinstance(candidate, QtWidgets.QWidget):
                return None
            try:
                top = candidate.window()
            except RuntimeError:
                return None
            if not isinstance(top, QtWidgets.QWidget) or top is self._panel:
                return None
            if top.objectName() == "bandscope_agent_dialog":
                return None
            if (top.windowFlags() & QtCore.Qt.WindowType_Mask) == QtCore.Qt.Tool:
                return None
            return top

        owner = _valid_owner(parent)
        if owner is not None:
            return owner
        for widget in list(getattr(self, "_host_widgets", ()) or ()):
            owner = _valid_owner(widget)
            if owner is not None:
                return owner
        for label in list(getattr(self, "_pet_labels", ()) or ()):
            owner = _valid_owner(label)
            if owner is not None:
                return owner
        app = QtWidgets.QApplication.instance()
        if app is not None:
            owner = _valid_owner(app.activeWindow())
            if owner is not None:
                return owner
            for top in app.topLevelWidgets():
                if isinstance(top, QtWidgets.QMainWindow):
                    owner = _valid_owner(top)
                    if owner is not None:
                        return owner
        return None

    def open_panel(self, *, parent: Any = None) -> Any:
        try:
            from .ui import create_agent_panel
        except Exception:
            return None
        owner = self._resolve_host_window(parent)
        if self._panel is not None:
            try:
                if owner is not None and hasattr(self._panel, "parentWidget") and self._panel.parentWidget() is None:
                    geo = self._panel.geometry()
                    flags = self._panel.windowFlags()
                    self._panel.setParent(owner, flags)
                    if geo.isValid():
                        self._panel.setGeometry(geo)
                if hasattr(self._panel, "expand"):
                    self._panel.expand()
                else:
                    self._panel.show()
                    self._panel.raise_()
                    self._panel.activateWindow()
                return self._panel
            except Exception:
                self._panel = None
        self._panel = create_agent_panel(self, parent=owner)
        try:
            if hasattr(self._panel, "expand"):
                self._panel.expand()
            else:
                self._panel.show()
        except Exception:
            pass
        return self._panel

    def attach_pet_label(self, label: Any) -> None:
        if label is not None and label not in self._pet_labels:
            self._pet_labels.append(label)
        self._refresh_pet()

    _PET_STATES = ("idle", "working", "waiting", "unread", "error")

    def _aggregate_pet_state(self) -> Tuple[str, str]:
        """按优先级汇总全部会话与后台任务的状态，避免低优先级事件覆盖提醒。"""
        from .pet import label_for_state

        has_error = False
        has_waiting_confirm = False
        has_paused = False
        has_working = bool(self.jobs.active_count())
        has_unread = False

        seen_ids = set()
        for sid, summary in self._session_summaries.items():
            seen_ids.add(sid)
            controller = self._controllers.get(sid)
            raw_state = str(
                (getattr(controller, "state", None) if controller is not None else None)
                or summary.get("state")
                or "idle"
            )
            if raw_state == "error":
                has_error = True
            elif raw_state in ("waiting_permission", "waiting_question", "waiting_plan"):
                has_waiting_confirm = True
            elif raw_state == "paused":
                has_paused = True
            elif raw_state in ("running", "waiting_background"):
                has_working = True
            if summary.get("unread"):
                has_unread = True

        for sid, controller in self._controllers.items():
            if sid in seen_ids or controller is None:
                continue
            raw_state = str(getattr(controller, "state", None) or "idle")
            if raw_state == "error":
                has_error = True
            elif raw_state in ("waiting_permission", "waiting_question", "waiting_plan"):
                has_waiting_confirm = True
            elif raw_state == "paused":
                has_paused = True
            elif raw_state in ("running", "waiting_background"):
                has_working = True

        if has_error:
            return "error", label_for_state("error")
        if has_waiting_confirm:
            return "waiting", label_for_state("waiting")
        if has_paused:
            return "waiting", "Agent 待恢复"
        if has_working:
            return "working", label_for_state("working")
        if has_unread:
            return "unread", label_for_state("unread")
        return "idle", label_for_state("idle")

    def _refresh_pet(self, state: Optional[str] = None, text: Optional[str] = None) -> None:
        from .pet import label_for_state

        if state is None:
            resolved_state, resolved_text = self._aggregate_pet_state()
        else:
            resolved_state = state if state in self._PET_STATES else "idle"
            resolved_text = text if text is not None else label_for_state(resolved_state)
        self._pet_state = resolved_state
        for label in list(self._pet_labels):
            try:
                if hasattr(label, "set_agent_state"):
                    label.set_agent_state(resolved_state, resolved_text)
                else:
                    label.setText(resolved_text)
                    label.setProperty("bandscopeAgentPetState", resolved_state)
            except Exception:
                try:
                    self._pet_labels.remove(label)
                except ValueError:
                    pass

    def set_pet_state(self, state: str, text: Optional[str] = None) -> None:
        self._refresh_pet(state, text)

    def export_state(self) -> Dict[str, Any]:
        sessions_state = []
        for session in self._sessions.values():
            sessions_state.append({
                "id": session.id,
                "title": session.title,
                "work_mode": session.work_mode,
                "project_id": session.project_id,
                "target": session.target,
                "updated": session.updated,
            })
        return {
            "schema_version": 1,
            "active_session_id": self.active_session_id,
            "sessions": sessions_state,
            "auth": self.auth.snapshot(),
            "projects": self.projects.export_state(),
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        if isinstance(state.get("auth"), Mapping):
            self.auth.restore(state["auth"])
        sessions_state = state.get("sessions")
        if isinstance(sessions_state, list):
            for item in sessions_state:
                if not isinstance(item, Mapping):
                    continue
                sid = str(item.get("id") or "")
                if not sid:
                    continue
                restored = self.sessions_store.load(sid)
                if restored is None:
                    continue
                restored.title = str(item.get("title") or restored.title)
                mode = item.get("work_mode")
                if mode in ("analysis", "authoring"):
                    restored.work_mode = mode
                restored.project_id = str(item.get("project_id") or "")
                restored.target = normalize_target(item.get("target"))
                self._sessions[sid] = restored
                self.conflicts.register_session(sid)
            active = str(state.get("active_session_id") or "")
            if active and active in self._sessions:
                self.active_session_id = active
        if isinstance(state.get("projects"), Mapping):
            self.projects.restore_state(state["projects"])

    # ------------------------------------------------------------------ MCP 桥接
    def start_mcp(self) -> Dict[str, Any]:
        if self.mcp_bridge is not None:
            return {"ok": True, "target": self.mcp_bridge.name}
        try:
            from .mcp_bridge import WindowBridge
        except Exception as exc:  # noqa: BLE001
            return failure("surface_unavailable", message=f"无法加载本地 MCP 桥接：{exc}")
        bridge = WindowBridge(None, self.pair_mcp_session, self._report_mcp_tool)
        try:
            name = bridge.open()
        except Exception as exc:  # noqa: BLE001
            return failure("surface_unavailable", message=str(exc)[:200])
        try:
            bridge.name = name
        except Exception:
            pass
        self.mcp_target = name
        self.mcp_bridge = bridge
        return {"ok": True, "target": name}

    def stop_mcp(self) -> None:
        bridge, self.mcp_bridge = self.mcp_bridge, None
        self.mcp_target = ""
        self.confirm_mcp_image = None
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                pass
            try:
                bridge.deleteLater()
            except Exception:
                pass

    def pair_mcp_session(self, client: str) -> Any:
        from .mcp import McpSession
        grant = McpSession(self, client)
        try:
            self._register_mcp_pair(self.active_session_id, grant)
        except Exception:
            pass
        return grant

    def _report_mcp_tool(self, name: str, args: Mapping[str, Any], data: Mapping[str, Any]) -> None:
        session = self.active_session()
        self._record_tool_call(session, name, args, data)

    def bind_mcp_bootstrap(self) -> None:
        """Register the --agent-mcp handler with the kernel bootstrap."""
        try:
            from bandscope.kernel import bootstrap as bootstrap_module
            from .mcp_bridge import main as mcp_main

            unregister = bootstrap_module.register_agent_mcp_handler(mcp_main)
            self.mcp_handler_unregister = unregister
            if self.ctx is not None:
                try:
                    self.ctx.track(unregister_disposable(unregister))
                except Exception:
                    pass
        except Exception:
            self.mcp_handler_unregister = None


def unregister_disposable(unregister: Any) -> Any:
    from bandscope.contracts.plugin import Disposable

    return Disposable(lambda: unregister(), label="agent-mcp-bootstrap")


def _record(item: Any) -> Any:
    if item is None:
        return None
    if isinstance(item, Mapping):
        return jsonable(dict(item))
    result: Dict[str, Any] = {}
    for name in getattr(item, "__dataclass_fields__", {}) or {}:
        result[name] = jsonable(getattr(item, name))
    if not result:
        return jsonable(item)
    return result


__all__ = ["AgentRuntime"]
