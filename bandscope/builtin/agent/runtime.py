# -*- coding: utf-8 -*-
"""builtin.agent 运行时：多会话并行、目标绑定、冲突协调、动态工具目录与服务编排。

全部宿主操作只经冻结契约声明的 core.* 服务方法与 ctx 贡献注册表；不导入
bandscope.app.*，也不访问旧主窗口私有字段。
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.exporting.file_commit import ExportCommit, observe_commit
from bandscope.contracts.agent import (
    AgentToolContribution,
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
)
from bandscope.contracts.errors import ErrorCode, NotAuthorizedError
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
from bandscope.kernel import compat as compat_module

from . import contracts_introspection, operations, read_batch, runtime_conflicts, target as target_module, tool_dispatch
from .task_state import (
    ATTENTION_ERROR,
    ATTENTION_IDLE,
    ATTENTION_PAUSED,
    ATTENTION_WAITING_ANSWER,
    ATTENTION_WAITING_CONFIRM,
    classify_attention,
    pick_primary_attention,
)
from .auth import AuthorizationManager
from .config import AgentConfig
from .jobs import JobRunner, cancel_requested
from .one_shot import FakeRunner, isolation_status, run_oneshot, select_input
from .project_groups import ProjectGroupStore
from .projects import ProjectService, TrialHost, project_activity
from .recovery import admit
from .sessions import (
    Session, SessionStore, auto_title, clean_history, jsonable, tool_entry,
)
from .skills import SkillStore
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
BUILTIN_PROJECT_GATE_TOOLS = tool_dispatch.BUILTIN_PROJECT_GATE_TOOLS
_CALIBRATION_WRITES = frozenset((
    "builtin.calibration.energy_zero", "builtin.calibration.energy_calibration",
    "builtin.calibration.momentum_zero", "builtin.calibration.momentum_calibration",
))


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


def _axis_order(values: np.ndarray) -> Tuple[str, bool, bool]:
    """Classify 1D axis values into (order, is_monotonic, is_uniform)."""
    if values.size == 0:
        return "empty", False, False
    if not bool(np.isfinite(values).all()):
        return "non_finite", False, False
    if values.size == 1:
        return "singleton", True, True
    diffs = np.diff(values)
    if np.all(diffs > 0):
        order, mono = "ascending", True
    elif np.all(diffs < 0):
        order, mono = "descending", True
    elif np.all(diffs == 0):
        return "constant", False, True
    else:
        return "non_monotonic", False, False
    scale = max(1.0, float(np.max(np.abs(diffs))))
    uniform = bool(np.allclose(diffs, diffs[0], rtol=1e-4, atol=1e-9 * scale))
    return order, mono, uniform


def _axis_brief(axis: Any, *, expected_size: Optional[int] = None) -> Dict[str, Any]:
    raw_values = getattr(axis, "values", None)
    if raw_values is None:
        values = np.asarray([], dtype=np.float64)
    else:
        values = np.asarray(raw_values, dtype=np.float64).reshape(-1)
    declared_unit = str(getattr(axis, "unit", "") or "").strip()
    size_ok = (expected_size is None) or (int(values.size) == int(expected_size))
    all_finite = values.size > 0 and bool(np.isfinite(values).all())
    order, is_monotonic, is_uniform = _axis_order(values)
    if raw_values is None:
        source = "index"
    elif not size_ok:
        source = "length_mismatch"
    elif not all_finite:
        source = "non_finite"
    elif declared_unit:
        source = "axis"
    else:
        source = "uncalibrated"
    physical_selectable = bool(size_ok and all_finite and declared_unit)
    is_flipped = bool(getattr(axis, "is_flipped_display", False))
    entry: Dict[str, Any] = {
        "role": str(getattr(axis, "role", "") or ""),
        "label": str(getattr(axis, "label", "") or ""),
        "unit": declared_unit if size_ok else "",
        "declared_unit": declared_unit,
        "source": source,
        "calibrated": physical_selectable,
        "physical_selectable": physical_selectable,
        "size": int(values.size),
        "expected_size": int(expected_size) if expected_size is not None else int(values.size),
        "order": order,
        "is_monotonic": is_monotonic,
        "is_uniform": is_uniform,
        "is_flipped_display": is_flipped,
    }
    finite = values[np.isfinite(values)]
    if finite.size and size_ok:
        entry["minimum"] = float(np.min(finite))
        entry["maximum"] = float(np.max(finite))
    return entry


def _snapshot_brief(snapshot: Any) -> Dict[str, Any]:
    if snapshot is None:
        return {"available": False}
    array = np.asarray(getattr(snapshot, "array", np.asarray([])))
    kind_val = str(getattr(getattr(snapshot, "kind", ""), "value", getattr(snapshot, "kind", ""))).lower()
    raw_axes = list(getattr(snapshot, "axes", ()) or ())
    order = operations.array_axis_order(snapshot, array.ndim)
    values, mask = operations.arrays_in_axis_order(snapshot)
    valid = np.isfinite(values)
    if mask is not None:
        valid &= mask
    axes: List[Dict[str, Any]] = []
    for idx, axis in enumerate(raw_axes):
        expected_size = int(values.shape[idx]) if idx < values.ndim else None
        axes.append(_axis_brief(axis, expected_size=expected_size))
    info: Dict[str, Any] = {
        "available": True,
        "kind": kind_val,
        "scope": str(getattr(getattr(snapshot, "scope", ""), "value", getattr(snapshot, "scope", ""))),
        "source_id": str(getattr(snapshot, "source_id", "") or ""),
        "data_generation": int(getattr(snapshot, "data_generation", 0) or 0),
        "shape": [int(size) for size in array.shape],
        "dtype": array.dtype.name,
        "array_axis_order": list(order),
        "finite": int(np.count_nonzero(valid)),
        "total": int(array.size),
        "axes": axes,
    }
    if getattr(snapshot, "frame_index", None) is not None:
        info["frame_index"] = int(snapshot.frame_index)
    if getattr(snapshot, "time_interval", None) is not None:
        try:
            info["time_interval"] = [float(v) for v in snapshot.time_interval]
        except (TypeError, ValueError):
            pass
    scan = getattr(snapshot, "scan", None)
    if scan is not None:
        scan_values = np.asarray(getattr(scan, "values", []))
        scan_type = str(getattr(scan, "scan_type", "") or "").strip()
        scan_unit = str(getattr(scan, "unit", "") or "").strip()
        if scan_type == "time" and not scan_unit:
            scan_unit = "fs"
        info["scan"] = {
            "scan_type": scan_type,
            "label": str(getattr(scan, "label", "") or ""),
            "unit": scan_unit,
            "size": int(scan_values.size),
        }
    if array.size and valid.any():
        finite = values[valid]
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
        get_service = getattr(ctx, "get_service", None)
        self.storage = get_service("kernel.storage_paths", required=False) if callable(get_service) else None
        check_data = getattr(self.storage, "check_data", None)
        self.projects = ProjectService(
            self.data_dir,
            authorization=self.auth,
            check_data=check_data,
            trial_host=trial_host,
            selftest_runner=selftest_runner,
            app_version=app_version or compat_module.KERNEL_APP_VERSION,
            bundled_root=Path(bundled_root) if bundled_root is not None else None,
            product_manifest_path=Path(product_manifest_path) if product_manifest_path is not None else None,
        )
        self.sessions_store = SessionStore(
            Path(session_root) if session_root is not None else self.data_dir / "sessions",
            check_storage=session_root is None and data_dir_value is not None,
            check_data=check_data if session_root is None else None,
        )
        self.project_groups = ProjectGroupStore(self.data_dir / "project_groups.json", check_data=check_data)
        self._sessions: Dict[str, Session] = {}
        self.active_session_id: str = ""
        self.conflicts = runtime_conflicts.RuntimeCoordinator()
        self._conflict_lock = threading.RLock()
        self.jobs = JobRunner()
        self._drafts: Dict[str, str] = {}
        self._session_summaries: Dict[str, Dict[str, Any]] = {}
        self._session_sources: Dict[str, set] = {}
        # A standalone scene has no source checkbox. Keep only its creating session's
        # page IDs, separately from data grants, and drop them on recipient change.
        self._session_scenes: Dict[str, set] = {}
        # Task-scoped artifact grants: (session_id, task_id, recipient_key) -> {"pages": set, "sources": set, "lineage": dict}
        # Kept strictly separate from manual user source selection (_session_sources).
        self._task_artifacts: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._task_artifact_revoked: set = set()  # (session_id, source_id) explicitly revoked by user
        self.viewed_session_id: Optional[str] = None
        self._mcp_pairs: Dict[str, List[Any]] = {}
        self._conflict_fork_notices: List[Dict[str, Any]] = []
        self._provider_store = provider_store
        self._config: Optional[AgentConfig] = None
        self.skill_store = SkillStore(storage=self.storage)
        self._controllers: Dict[str, Any] = {}
        self._measure_results: Dict[str, Dict[str, Any]] = {}
        self._committed_results: Dict[Tuple[str, str], str] = {}
        self._reviews: Dict[str, Dict[str, Any]] = {}
        self._unresolved_conflicts: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._dispute_overrides: set = set()
        self._request_cache: Dict[Any, Tuple[Any, ...]] = {}
        self._request_lock = threading.Lock()
        self._images: Dict[str, bytes] = {}
        self._plot_refs: Dict[str, Dict[str, Any]] = {}
        self._current_caller_id: str = "agent"
        self._pet_state: str = "idle"
        self._suppress_tool_record = False
        self.auth_generation: int = 0
        self._binding_generations: Dict[str, int] = {}
        self._target_generations: Dict[str, int] = {}
        self._source_revocations: Dict[Tuple[str, str], int] = {}
        self.read_batch_concurrency: Dict[str, int] = dict(read_batch.DEFAULT_CONCURRENCY)
        self.confirm_callback = confirm_callback
        self.confirm_mcp_pair = None
        self.mcp_pair_fallback = None
        self.confirm_mcp_image = None
        self.choice_callback = choice_callback
        self.export_dir: Optional[Path] = Path(export_dir) if export_dir is not None else None
        self.export_generation = 0
        self.oneshot_runner_factory = oneshot_runner_factory
        self.oneshot_timeout = 30.0
        self.mcp_bridge: Any = None
        self.mcp_target: str = ""
        self.mcp_handler_unregister: Optional[Any] = None
        self._pet_labels: List[Any] = []
        self._buoy: Any = None
        self._morph_overlay: Any = None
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
                skill_store=self.skill_store,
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

    def take_image(self, image_id: str, *, caller_id: Optional[str] = None,
                   session_id: Optional[str] = None) -> Optional[bytes]:
        key = str(image_id or "")
        if not key:
            return None
        if caller_id is not None or session_id is not None:
            ref = self._plot_refs.get(key)
            if not isinstance(ref, Mapping):
                # Missing metadata means expired or unknown ownership: refuse and do not consume.
                return None
            if caller_id is not None:
                expected_caller = str(ref.get("caller_id") or "")
                if not expected_caller or expected_caller != str(caller_id):
                    return None
            if session_id is not None:
                expected_session = str(ref.get("session_id") or "")
                if not expected_session or expected_session != str(session_id):
                    return None
        return self._images.pop(key, None)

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
        self._session_scenes.clear()
        self._mcp_pairs.clear()
        self._conflict_fork_notices.clear()
        self._measure_results.clear()
        self._reviews.clear()
        self._unresolved_conflicts.clear()
        self._dispute_overrides.clear()
        self._images.clear()
        self._plot_refs.clear()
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
        with self._conflict_lock:
            self.conflicts.release_session(session_id)
        for job in self.jobs.cancel_session(session_id):
            try:
                job.cancel()
            except Exception:
                pass
        self._drafts.pop(str(session_id or ""), None)
        self._session_summaries.pop(str(session_id or ""), None)
        self._session_sources.pop(str(session_id or ""), None)
        self._clear_session_evidence_refs(str(session_id or ""))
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
        grant = self._external_grant()
        if grant is not None:
            return [self._sessions[grant.session_id].summary()] if self._grant_active(grant) else []
        rows = [session.summary() for session in self._sessions.values()]
        rows.extend(self.sessions_store.disk_summaries(self._sessions))
        rows.sort(key=lambda row: float(row["updated"] or 0), reverse=True)
        for row in rows:
            sid = row["session_id"]
            live = self._summary(sid)
            row["active"] = sid == self.active_session_id
            row["unread"] = bool(live.get("unread"))
            row["state"] = live.get("state") or row["state"]
        return rows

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

    def _clear_session_evidence_refs(self, session_id: str) -> None:
        sid = str(session_id or "")
        self._session_scenes.pop(sid, None)
        for store in (self._measure_results, self._reviews, self._plot_refs):
            for key in [k for k, v in store.items() if isinstance(v, Mapping) and str(v.get("session_id") or "") == sid]:
                item = store.pop(key, None)
                if store is self._plot_refs and isinstance(item, Mapping):
                    self._images.pop(str(key), None)
        for key in [k for k in list(self._unresolved_conflicts) if k[0] == sid]:
            self._unresolved_conflicts.pop(key, None)
        for key in [k for k in list(self._dispute_overrides) if k[0] == sid]:
            self._dispute_overrides.discard(key)

    def approve_numeric_despite_dispute(self, session_id: Optional[str], result_id: str) -> Dict[str, Any]:
        """Explicit user decision to keep a disputed result as numeric-only (still goes through normal auth)."""
        sid = str(session_id or self.active_session_id or "")
        rid = str(result_id or "").strip()
        if not rid or (sid, rid) not in self._unresolved_conflicts:
            return failure("not_found", message="当前会话没有该结果的未解决争议。")
        self._dispute_overrides.add((sid, rid))
        return {"ok": True, "session_id": sid, "result_id": rid, "mode": "numeric_only_with_unresolved_dispute"}

    def unresolved_conflicts_for(self, session_id: Optional[str], result_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        sid = str(session_id or self.active_session_id or "")
        wanted = set(str(r) for r in result_ids) if result_ids is not None else None
        out: List[Dict[str, Any]] = []
        for (conflict_sid, rid), record in self._unresolved_conflicts.items():
            if conflict_sid != sid:
                continue
            if wanted is not None and rid not in wanted:
                continue
            out.append(dict(record))
        return out

    def release_recipient_access(self, session_id: str) -> None:
        """Retain the local conversation, never transfer a previous provider's grants."""
        self._revoke_mcp(session_id)
        for source in self._session_sources.get(session_id) or ():
            stamp = (session_id, source)
            self._source_revocations[stamp] = self._source_revocations.get(stamp, 0) + 1
        # Absence of a selection record denotes a caller outside the chat UI.
        # Keep an explicit empty set, including when returning to a saved target.
        self._session_sources[session_id] = set()
        self._clear_session_evidence_refs(session_id)
        self.clear_task_artifacts(session_id)
        self.bump_binding_generation(session_id)

    def toggle_source(self, session_id: Optional[str], source_id: str, on: bool) -> List[str]:
        key = str(session_id or self.active_session_id or "")
        source_id = str(source_id or "")
        if not key or not source_id:
            return self.selected_sources(key)
        selected = set(self._session_sources.get(key) or set())
        if on:
            selected.add(source_id)
            self._task_artifact_revoked.discard((key, source_id))
        else:
            if source_id in selected:
                self._revoke_mcp(key)
            selected.discard(source_id)
            # Manual revocation immediately invalidates task-scoped grants derived from this source.
            self._task_artifact_revoked.add((key, source_id))
            stamp = (key, source_id)
            self._source_revocations[stamp] = self._source_revocations.get(stamp, 0) + 1
            self._revoke_task_artifacts_for_source(key, source_id)
        self._session_sources[key] = selected
        self._binding_generations[key] = int(self._binding_generations.get(key, 0)) + 1
        return sorted(selected)

    def _task_grant_key(
        self,
        session: Optional[Session],
        *,
        task_id: str = "",
        recipient_key: str = "",
    ) -> Optional[Tuple[str, str, str]]:
        if session is None:
            return None
        ctx = tool_dispatch.current_call_context()
        eff_task = str(task_id or (ctx.task_id if ctx is not None else "") or "")
        if not eff_task:
            task_snap = getattr(session, "task", None)
            if isinstance(task_snap, Mapping):
                if str(task_snap.get("state") or "") in ("done", "stopped"):
                    return None
                eff_task = str(task_snap.get("id") or "")
        if not eff_task:
            return None
        eff_recipient = str(recipient_key or getattr(session, "recipient_key", "") or "")
        return (str(session.id), eff_task, eff_recipient)

    def register_task_artifact(
        self,
        session: Optional[Session],
        *,
        task_id: str,
        page_id: str,
        source_id: str = "",
        parent_page_id: str = "",
        recipient_key: str = "",
        existed_before: bool = False,
        caller: str = "agent",
    ) -> bool:
        """Grant task-scoped access to a host-confirmed newly created artifact.

        Never alters manual user source selection, never grants access to
        pre-existing/unattributed IDs, and never leaks across tasks/sessions/
        recipients/MCP callers.
        """
        if session is None or caller != "agent" or existed_before:
            return False
        pid = str(page_id or "").strip()
        sid = str(source_id or "").strip()
        parent_pid = str(parent_page_id or "").strip()
        if not pid or not task_id:
            return False
        if sid and (str(session.id), sid) in self._task_artifact_revoked:
            return False
        # Verify lineage: either parent_page_id was authorized for this task/session,
        # or source_id is authorized for this session (or derived from a task artifact).
        key = self._task_grant_key(session, task_id=str(task_id), recipient_key=recipient_key)
        if key is None:
            return False
        if sid and session.id in self._session_sources:
            parent_allowed = bool(parent_pid and self.can_access_page(
                session, parent_pid, caller=caller, task_id=task_id, recipient_key=recipient_key
            ))
            source_allowed = self.source_selected(session, sid)
            if not source_allowed and not parent_allowed:
                return False
        grant = self._task_artifacts.setdefault(
            key, {"pages": set(), "page_sources": {}, "lineage": {}}
        )
        grant["pages"].add(pid)
        if sid:
            # Record parent source strictly for revocation tracking — NEVER grant
            # whole-source access, which would expose unrelated pages Q in the same source!
            grant["page_sources"][pid] = sid
        if parent_pid:
            grant["lineage"][pid] = parent_pid
        return True

    def start_conflict_task(self, session_id: str, task_id: str) -> bool:
        """Explicit recovery may reopen a task. A delayed tool call cannot."""
        session = self._sessions.get(session_id)
        if session is None or not task_id:
            return False
        with self._conflict_lock:
            return self.conflicts.ensure_task(session_id, task_id, session.target)

    def clear_task_artifacts(self, session_id: str, task_id: str = "") -> None:
        """Release task grants and resource claims together, including cancelled tasks."""
        sid = str(session_id or "")
        tid = str(task_id or "")
        with self._conflict_lock:
            if tid:
                self.conflicts.note_task_end(sid, tid)
            elif sid:
                self.conflicts.release_session(sid)
                if sid in self._sessions:
                    self.conflicts.register_session(sid)
        for k in list(self._task_artifacts):
            if k[0] == sid and (not tid or k[1] == tid):
                self._task_artifacts.pop(k, None)

    def _revoke_task_artifacts_for_source(self, session_id: str, source_id: str) -> None:
        sid = str(session_id or "")
        src = str(source_id or "")
        for k, grant in list(self._task_artifacts.items()):
            if k[0] != sid:
                continue
            page_sources = grant.get("page_sources", {})
            revoked_pages = [pid for pid, psid in page_sources.items() if psid == src]
            for pid in revoked_pages:
                grant["pages"].discard(pid)
                page_sources.pop(pid, None)
            if not grant.get("pages"):
                self._task_artifacts.pop(k, None)

    def _task_grant_for(
        self,
        session: Optional[Session],
        *,
        caller: str = "agent",
        task_id: str = "",
        recipient_key: str = "",
    ) -> Optional[Dict[str, Any]]:
        if session is None or caller != "agent":
            return None
        ctx = tool_dispatch.current_call_context()
        if ctx is not None and ctx.caller != "agent":
            return None
        key = self._task_grant_key(session, task_id=task_id, recipient_key=recipient_key)
        if key is None:
            return None
        # Do not grant after task has reached a terminal state.
        task_snap = getattr(session, "task", None)
        if isinstance(task_snap, Mapping) and str(task_snap.get("id") or "") == key[1]:
            if str(task_snap.get("state") or "") in ("done", "stopped"):
                return None
        return self._task_artifacts.get(key)

    def can_access_source(
        self,
        session: Optional[Session],
        source_id: Optional[str],
        *,
        caller: str = "agent",
        task_id: str = "",
        recipient_key: str = "",
    ) -> bool:
        """Shared access check for sources: manual selection OR active task-scoped creation."""
        if not source_id:
            return True
        sid = str(source_id).strip()
        grant = self._external_grant()
        if grant is not None and sid not in grant.sources:
            return False
        if session is not None and (str(session.id), sid) in self._task_artifact_revoked:
            return False
        if self.source_selected(session, sid):
            return True
        return False

    def can_access_page(
        self,
        session: Optional[Session],
        page_id: Optional[str],
        *,
        caller: str = "agent",
        task_id: str = "",
        recipient_key: str = "",
    ) -> bool:
        """Shared access check for pages: manual source selection OR active task-scoped artifact."""
        if not page_id:
            return True
        pid = str(page_id).strip()
        external = self._external_grant()
        if external is not None:
            page = self.workspace.get_page(pid) if self.workspace is not None else None
            if page is None:
                return False
            sid = getattr(page, "source_id", None)
            return self.can_access_source(session, sid, caller="mcp") if sid else pid in external.pages
        if session is None or self.workspace is None:
            return True
        page = self.workspace.get_page(pid)
        src = str(getattr(page, "source_id", "") or "")
        if not src and operations.is_scene(self, page):
            return caller == "agent" and (
                pid in self._session_scenes.get(session.id, ())
                or pid == (session.target or {}).get("page_id")
            )
        if session.id not in self._session_sources:
            return True
        grant = self._task_grant_for(session, caller=caller, task_id=task_id, recipient_key=recipient_key)
        if grant and pid in grant.get("pages", ()):
            # Double-check its source wasn't explicitly revoked.
            if src and (str(session.id), src) in self._task_artifact_revoked:
                return False
            return True
        return self.can_access_source(session, src, caller=caller, task_id=task_id, recipient_key=recipient_key)

    def binding_generation(self, session_id: Optional[str] = None) -> int:
        key = str(session_id or self.active_session_id or "")
        return int(self._binding_generations.get(key, 0))

    def explicit_page_binding(self, session_id: str, name: str, args: Mapping[str, Any]) -> Optional[tuple]:
        """Only a single explicit, granted page can survive changes to unrelated checkboxes."""
        if name == "run_plugin_action":
            name, args = str(args.get("tool_id") or ""), args.get("params") or {}
        operation = name.replace(":", ".")
        if operation != "measure" and operation not in _CALIBRATION_WRITES:
            return None
        page_id = str(args.get("page_id") or "")
        implicit = operation in _CALIBRATION_WRITES and not page_id
        if implicit:
            page_id = self.target_page_id({}, self._sessions.get(session_id)) or ""
        if not page_id or self.workspace is None:
            return None
        page = self.workspace.get_page(page_id)
        source_id = getattr(page, "source_id", None)
        if not source_id or source_id not in self._session_sources.get(session_id, ()):
            return None
        stamp = ("explicit_page", operation, page_id, source_id, self._target_generations.get(session_id, 0),
                 self._source_revocations.get((session_id, source_id), 0))
        if operation in _CALIBRATION_WRITES:
            source = next((s for s in self.workspace.list_sources() if s.source_id == source_id), None)
            if implicit:
                stamp = ("implicit_calibration", *stamp[1:], self.binding_generation(session_id))
            return (*stamp, getattr(source, "data_generation", None), self.page_revision(page_id))
        return stamp

    def bump_binding_generation(self, session_id: Optional[str] = None) -> int:
        key = str(session_id or self.active_session_id or "")
        self._target_generations[key] = self._target_generations.get(key, 0) + 1
        val = int(self._binding_generations.get(key, 0)) + 1
        self._binding_generations[key] = val
        return val

    def set_read_batch_concurrency(
        self,
        *,
        measure: Optional[int] = None,
        read_project_file: Optional[int] = None,
    ) -> Dict[str, int]:
        """Configure per-tool read-batch concurrency (1 or 2) for new batches."""
        if measure is not None:
            self.read_batch_concurrency["measure"] = read_batch.normalize_concurrency(measure)
        if read_project_file is not None:
            self.read_batch_concurrency["read_project_file"] = read_batch.normalize_concurrency(read_project_file)
        return dict(self.read_batch_concurrency)

    def get_read_batch_concurrency(self) -> Dict[str, int]:
        return dict(self.read_batch_concurrency)

    def set_export_directory(self, path: Any) -> Dict[str, Any]:
        if path in (None, ""):
            if self.export_dir is not None:
                self.export_generation += 1
                self._revoke_mcp()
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
        if resolved != self.export_dir:
            self.export_generation += 1
            self._revoke_mcp()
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

    def _approve_mcp_client(self, client: str) -> Any:
        from .mcp import approve_client
        return approve_client(self, client)

    def pair_mcp_session(self, client: str) -> Any:
        """In-process factory. The production bridge must first obtain local consent."""
        from .mcp import McpSession
        return McpSession(self, client)

    def mcp_pairs_for(self, session_id: Optional[str]) -> List[Any]:
        return [g for g in self._mcp_pairs.get(str(session_id or ""), ()) if self._grant_active(g)]

    def _register_mcp_pair(self, session_id: str, grant: Any) -> None:
        if self._closed or not session_id or session_id not in self._sessions:
            grant.revoke()
            return
        grants = self._mcp_pairs.setdefault(session_id, [])
        grants[:] = [g for g in grants if g.active]
        if grant not in grants:
            grants.append(grant)

    def _revoke_mcp(self, session_id: Optional[str] = None) -> None:
        for sid, grants in list(self._mcp_pairs.items()):
            if session_id is None or sid == session_id:
                for grant in grants:
                    grant.revoke()
                self._mcp_pairs.pop(sid, None)

    def _grant_active(self, grant: Any) -> bool:
        if self._closed or grant is None or not getattr(grant, "active", False):
            return False
        sid = grant.session_id
        session = self._sessions.get(sid)
        if not session or not any(g is grant for g in self._mcp_pairs.get(sid, ())):
            return False
        if (grant.level != self.auth.level_value()
                or grant.project_id != (session.project_id or "")
                or grant.directory != (str(Path(self.export_dir).resolve()) if self.export_dir else "")
                or not grant.sources.issubset(self._session_sources.get(sid, ()))
                or (grant.pages and (session.target or {}).get("page_id") not in grant.pages)):
            grant.revoke()
            return False
        return True

    @staticmethod
    def _external_grant() -> Any:
        call = tool_dispatch.current_call_context()
        return call.mcp_grant if call else None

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
        if any(g.pages and target["page_id"] not in g.pages for g in self.mcp_pairs_for(session.id)):
            self._revoke_mcp(session.id)
        session.target = target
        self.bump_binding_generation(session.id)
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
                    selection_revision = int(body.get("revision", body.get("creation_revision")) or 0)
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

    def _check_mcp_scope(self, session: Session, name: str, args: Mapping[str, Any],
                         contribution: Any, grant: Any) -> None:
        """Re-evaluate mutable session state after every local consent dialog."""
        if not self._grant_active(grant):
            raise Rejected("revoked", executed=False)
        if args.get("project_id") and args["project_id"] != grant.project_id:
            raise Rejected("not_authorized", reason="project_not_granted", executed=False)
        if name in ("export_1d", "export_map") and not grant.directory:
            raise Rejected("not_authorized", reason="directory_not_granted", executed=False)
        if name == "run_oneshot_code" and not grant.directory and any(
                output.get("filename") for output in args.get("outputs", ())):
            raise Rejected("not_authorized", reason="directory_not_granted", executed=False)
        if contribution is None:
            return
        for key in ("target_path", "path", "source_path"):
            if args.get(key):
                path = Path(str(args[key]))
                if (not grant.directory or not path.is_absolute()
                        or not path.resolve().is_relative_to(Path(grant.directory))):
                    raise Rejected("not_authorized", reason="directory_not_granted", executed=False)
        if self.workspace is None:
            return
        # A contribution without any page parameters may still read the active canvas.
        # Task queries use their own origin-bound reference and must survive a focus change.
        targets = ("page_id", "view_id", "source_id", "result_page_id", "source_page_id")
        if not any(args.get(k) for k in targets) and not args.get("task_id"):
            view = self.workspace.active_view()
            active = self.workspace.active_page()
            if (not self.can_access_page(session, getattr(view, "page_id", None), caller="mcp")
                    or not self.can_access_page(session, getattr(active, "page_id", None), caller="mcp")
                    or not self.can_access_source(session, getattr(view, "source_id", None), caller="mcp")):
                raise Rejected("not_authorized", reason="implicit_target_not_granted", executed=False)

    def _check_tool_sources(
        self,
        session: Optional[Session],
        name: str,
        args: Mapping[str, Any],
        *,
        caller: str = "agent",
        task_id: str = "",
    ) -> None:
        canonical = name.replace(":", ".")
        if canonical == "builtin.persistence.save_recipe":
            # A recipe includes the ancestor chain, possibly across sources.
            if not session or not self.workspace or not str(args.get("page_id") or "").strip():
                raise Rejected("invalid_arguments", field="page_id", reason="missing_target", executed=False)
            self.selected_sources(session.id)
            current = str(args["page_id"]).strip()
            seen = set()
            while current:
                if current in seen:
                    raise Rejected("stale_target", field="page_id", reason="invalid_chain", executed=False)
                seen.add(current)
                if not self.can_access_page(session, current, caller=caller, task_id=task_id):
                    raise Rejected("not_authorized", field="page_id", reason="recipe_scope", executed=False,
                                   message="请先勾选目标页及其上游页面所需的数据源。")
                page = self.workspace.get_page(current)
                if page is None:
                    raise Rejected("stale_target", field="page_id", executed=False)
                current = str(getattr(page, "parent_page_id", "") or "")
        if canonical in _CALIBRATION_WRITES or canonical in (
            "builtin.calibration.preview_calibration", "builtin.calibration.request_calibration_commit",
            "builtin.calibration.cancel_calibration", "builtin.calibration.export_calibrated",
        ):
            if not args.get("source_id") and not args.get("page_id"):
                raise Rejected("invalid_arguments", field="source_id", reason="missing_target",
                               message="定标必须明确指定 source_id 或 page_id。", executed=False)
            if self.workspace is None or session is None:
                raise Rejected("input_unavailable", reason="missing_workspace", executed=False)
            page_id = args.get("page_id")
            source_id = args.get("source_id")
            if page_id:
                page = self.workspace.get_page(page_id)
                resolved = getattr(page, "source_id", None)
                if not resolved or (source_id and resolved != source_id):
                    raise Rejected("stale_target", field="page_id", executed=False)
                source_id = resolved
            if source_id not in self.available_source_ids():
                raise Rejected("stale_target", field="source_id", executed=False)
            if not self.can_access_source(session, source_id, caller=caller, task_id=task_id):
                raise Rejected("not_authorized", field="source_id", executed=False)
        if args.get("result_page_id") and self.workspace is not None:
            result_page = self.workspace.get_page(args["result_page_id"])
            if result_page is None:
                raise Rejected("stale_target", field="result_page_id", executed=False)
            if not self.can_access_page(session, result_page.page_id, caller=caller, task_id=task_id):
                raise Rejected("not_authorized", field="result_page_id", executed=False)
        if not session or self.workspace is None:
            return

        def reject_target() -> None:
            explicit = any(args.get(key) for key in ("page_id", "source_id", "view_id", "source_page_id",
                                                      "parent_page_id", "other_page_id", "result_page_id"))
            reason = ("explicit_target_not_granted" if explicit else
                      "bound_target_revoked" if session.target else "implicit_target_not_granted")
            raise Rejected("not_authorized", reason=reason, executed=False,
                           message="请先在对话窗的「数据源」中勾选目标数据源。",
                           next_action="请确认该会话获准使用的目标，再用明确的 page_id 重试。")

        def require_source(source_id: Any) -> None:
            if not self.can_access_source(session, source_id, caller=caller, task_id=task_id):
                reject_target()

        def require_page(page_id: Any) -> None:
            if page_id and not self.can_access_page(session, str(page_id).strip(), caller=caller, task_id=task_id):
                reject_target()

        require_source(args.get("source_id"))
        if canonical.startswith("builtin.crop_selection.") and not (args.get("view_id") or args.get("page_id")):
            active = self.workspace.active_view()
            require_page(getattr(active, "page_id", None))
            require_source(getattr(active, "source_id", None))
        pages = {str(args[key]).strip() for key in ("page_id", "parent_page_id", "other_page_id",
                                                     "source_page_id", "result_page_id") if args.get(key)}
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
                active_v = self.workspace.active_view()
                active_pid = getattr(active_v, "page_id", None)
                if active_pid:
                    require_page(active_pid)
                else:
                    require_source(getattr(active_v, "source_id", None))
        # Standalone scene geometry is fully specified in the request. No active
        # sample is read or inherited. Explicit page, source and view checks still apply.
        if (name == "create_result" and not args.get("source_id") and not args.get("parent_page_id")
                and operations.scene_provider(self, args.get("page_kind")) is None):
            active_p = self.workspace.active_page()
            active_pid = getattr(active_p, "page_id", None)
            if active_pid:
                if not self.can_access_page(session, active_pid, caller=caller, task_id=task_id):
                    raise Rejected(
                        "not_authorized", reason="implicit_target_not_granted", field="parent_page_id", executed=False,
                        message="没有提供结果的来源，未授权的当前页面不能作为默认目标。",
                        next_action="若从已获准的页面计算，请把该页面的 page_id 填在 create_result 顶层 parent_page_id，"
                                    "source_id 填同一页面的来源。多批数据可分别登记到各自的父页。无需勾选无关页面。",
                    )
            else:
                require_source(getattr(active_p, "source_id", None))
        for page_id in pages:
            if page_id:
                require_page(page_id)
        views = {str(args[key]).strip() for key in ("view_id", "other_view_id", "target_view_id") if args.get(key)}
        if views:
            matched = set()
            for view in self.workspace.list_views():
                if view.view_id in views:
                    matched.add(view.view_id)
                    if (view.view_id == args.get("view_id") and args.get("page_id")
                            and getattr(view, "page_id", None) != args["page_id"]
                            and name != "manage_view"):
                        raise Rejected("stale_target", field="view_id", executed=False)
                    if getattr(view, "page_id", None):
                        require_page(view.page_id)
                    else:
                        require_source(view.source_id)
            if matched != views:
                raise Rejected("view_not_found", field="view_id", executed=False)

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
        """Render models can be maps, curves or bundles. Only expose a matching numeric snapshot."""
        page = self.workspace.get_page(page_id) if self.workspace is not None else None
        if page is None:
            return None, None
        view_ids = [str(view.view_id) for view in self._page_views(page_id) if getattr(view, "view_id", None)]
        if operations.is_scene(self, page):
            # Geometry must never be measured as if it were a parent volume.
            return None, view_ids[0] if view_ids else None
        for view_id in view_ids:
            if self.canvas is not None:
                try:
                    snapshot = self.canvas.capture_view_snapshot(view_id)
                except Exception:
                    continue
                if operations.page_snapshot_compatible(page, snapshot):
                    return snapshot, view_id
        provider_snapshot = self._provider_snapshot(page_id)
        primary_view = view_ids[0] if view_ids else None
        if operations.page_snapshot_compatible(page, provider_snapshot):
            return provider_snapshot, primary_view
        if self.data is not None:
            for view_id in [*view_ids, None]:
                target = {"view_id": view_id} if view_id else {"page_id": page_id}
                try:
                    snapshot = self.data.capture_view_data(scope="displayed_current", **target)
                except Exception:
                    continue
                if operations.page_snapshot_compatible(page, snapshot):
                    return snapshot, view_id or primary_view
        return None, None

    # ------------------------------------------------------------------ 动态工具目录
    def _action_access(self) -> Any:
        getter = getattr(self.ctx, "get_service", None)
        return getter("kernel.action_access", required=False) if getter else None

    def _allows_action(self, item: Any, channel: Optional[str] = None) -> bool:
        access = self._action_access()
        if access is None:
            return True
        if not channel:
            channel = "external" if self._external_grant() is not None else "internal"
        return bool(access.allows(item, channel))

    def _live_contributions(self, channel: Optional[str] = None) -> List[AgentToolContribution]:
        if self.ctx is None:
            return []
        try:
            items = list(self.ctx.contributions(EXT_AGENT_TOOLS) or ())
        except Exception:
            return []
        contributions: List[AgentToolContribution] = []
        for item in items:
            if isinstance(item, AgentToolContribution) and self._allows_action(item, channel):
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

    def catalog(self, *, channel: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        entries: Dict[str, Dict[str, Any]] = {}
        for name, spec in TOOLS.items():
            entries[name] = {"tool": spec, "contribution": None, "source": "builtin", "op_class": spec.op_class or AuthorizationClass.READ}
        for item in self._live_contributions(channel):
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

    def mcp_tools(self, *, grant: Any = None) -> Dict[str, Tool]:
        """No grant is the offline upper bound. Live connections always supply their own."""
        if grant is not None and not self._grant_active(grant):
            return {}
        tools: Dict[str, Tool] = {}
        for name, entry in self.catalog(channel="external").items():
            if name in ("search_project_files", "edit_project_file"):
                continue
            spec: Tool = entry["tool"]
            if name == "read_project_file":
                legacy_props = {k: v for k, v in spec.properties.items() if k in ("project_id", "path")}
                spec = Tool(
                    "读取工程内单个相对文件及内容摘要（供后续带基线写入）。只读。",
                    legacy_props,
                    ("project_id", "path"),
                    version=spec.version,
                    scopes=spec.scopes,
                    interaction=spec.interaction,
                    op_class=spec.op_class,
                )
            tools[name] = spec
        return tools

    def catalog_for_mcp(self) -> Dict[str, Dict[str, Any]]:
        entries = self.catalog(channel="external")
        tools = self.mcp_tools()
        result: Dict[str, Dict[str, Any]] = {}
        for name, tool in tools.items():
            entry = entries[name]
            description = tool.description
            contribution = entry.get("contribution")
            if contribution is not None:
                description = f"{contribution.title}：{contribution.description_plain}"
            result[name] = {"name": name, "description": description, "inputSchema": tool.schema()}
        return result

    # ------------------------------------------------------------------ 授权裁决
    def set_authorization_level(self, level: Any) -> Dict[str, Any]:
        previous = self.auth.level_value()
        value = self.auth.set_level(level)
        if previous != value.value:
            self._revoke_mcp()
        self.auth_generation += 1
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

    approved_tool_call = runtime_conflicts.approved_tool_call

    def _confirm(self, prompt: Mapping[str, Any]) -> bool:
        approval = runtime_conflicts.APPROVAL.get()
        if approval is not None and approval.consume(self, prompt):
            return True
        grant = self._external_grant()
        callback = self.confirm_callback
        if grant is not None and self.mcp_bridge is not None:
            callback = self.mcp_pair_fallback
        if callback is None:
            return False
        try:
            approved = callback(dict(prompt)) is True
            return approved and (grant is None or self._grant_active(grant))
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

    # ------------------------------------------------------------------ 工程访问边界
    def _is_phase1_project_call(self, name: str, args: Mapping[str, Any]) -> bool:
        if name in ("search_project_files", "edit_project_file"):
            return True
        if name == "read_project_file" and ("start_line" in args or "end_line" in args):
            return True
        return False

    def _check_project_boundary(
        self,
        session: Optional[Session],
        name: str,
        args: Mapping[str, Any],
        *,
        caller: str = "agent",
    ) -> None:
        if (caller == "agent" and name in ("write_project_file", "delete_project_file")
                and session is not None):
            # Unbound, taskless service calls predate the conversation picker. An
            # actual controller or explicit task may only modify its own project.
            call = tool_dispatch.current_call_context()
            ctrl = self._controllers.get(session.id)
            if ctrl is not None or (call and call.task_id):
                if getattr(ctrl, "builtin", None) == "plan" or getattr(ctrl, "plan_pending", False):
                    raise Rejected("not_authorized", reason="plan_mode", executed=False)
                pid = str(args.get("project_id") or "").strip()
                bound = str(session.project_id or "").strip()
                creating = (not bound and name == "write_project_file"
                            and args.get("path") == "plugin.json" and args.get("baseline") == ""
                            and session.work_mode == "authoring" and not self.projects.exists(pid))
                if not creating and (not bound or pid != bound):
                    raise Rejected("not_authorized", executed=False,
                                   reason="project_mismatch" if bound else "project_not_bound",
                                   message="请先在当前对话绑定要修改的作品，原工程未改动。",
                                   next_action="选择工程后重新读取文件和摘要，再提交修改。")
        is_ranged_read = (name == "read_project_file" and ("start_line" in args or "end_line" in args))
        is_read_tool = name in ("read_project_file", "search_project_files")
        if name != "edit_project_file" and not is_read_tool:
            return
        if name == "read_project_file":
            if caller == "mcp":
                if is_ranged_read:
                    raise Rejected("invalid_arguments", reason="unexpected_field", field="arguments",
                                   executed=False, message="外部 MCP 的读取接口仅接受原参数 project_id 和 path。")
                return
            if getattr(self.config, "chat_only", False):
                raise Rejected("not_authorized", reason="chat_only", executed=False,
                               message="仅问答模式不提供工程工具。")
            # 整文件与分段读取采用一致的只读规则：允许读取已有参考工程，不要求绑定也不切换写入目标。
            return
        if caller == "mcp":
            raise Rejected("not_authorized", reason="caller_not_allowed", executed=False,
                           message="外部 MCP 不提供此工程搜索或编辑工具。")
        if getattr(self.config, "chat_only", False):
            raise Rejected("not_authorized", reason="chat_only", executed=False,
                           message="仅问答模式不提供工程工具。")
        if session is None or getattr(session, "work_mode", "analysis") != "authoring":
            raise Rejected("not_authorized", reason="wrong_mode", executed=False,
                           message="仅插件制作模式可使用此工程工具。")
        if is_read_tool:
            # 工程搜索与读取一致，允许在制作模式下只读检索已有参考工程，不要求绑定也不切换写入目标。
            return
        ctrl = self._controllers.get(session.id)
        if name == "edit_project_file" and ctrl is not None:
            if getattr(ctrl, "builtin", None) == "plan" or bool(getattr(ctrl, "plan_pending", False)):
                raise Rejected("not_authorized", reason="plan_mode", executed=False,
                               message="计划模式（含待确认计划）不允许局部编辑工程文件。")
        bound_pid = str(getattr(session, "project_id", "") or "").strip()
        if not bound_pid:
            raise Rejected("not_authorized", reason="project_not_bound", executed=False,
                           next_action="请先在当前会话选择或创建并绑定一个插件工程。",
                           message="当前会话尚未绑定插件工程。")
        target_pid = str(args.get("project_id") or "").strip()
        if target_pid != bound_pid:
            raise Rejected("not_authorized", reason="project_mismatch", executed=False,
                           next_action=f"只能访问当前会话已绑定的工程 {bound_pid}。",
                           message="不能访问未绑定的其他工程。")

    def check_project_boundary(
        self,
        session_id: Optional[str],
        name: str,
        args: Mapping[str, Any],
        *,
        caller: str = "agent",
    ) -> Optional[Dict[str, Any]]:
        """Re-check project binding/mode/plan/auth boundary after async waits."""
        session = self._session_or_active(session_id)
        try:
            self._check_project_boundary(session, name, args, caller=caller)
        except Rejected as exc:
            return exc.receipt()
        if name in ("search_project_files", "edit_project_file", "read_project_file"):
            op_class = AuthorizationClass.PROJECT_EDIT if name == "edit_project_file" else AuthorizationClass.READ
            decision = self.auth.decide(op_class)
            if not decision.allowed:
                return {
                    "ok": False,
                    "error_code": "not_authorized",
                    "reason": "authorization_changed",
                    "executed": False,
                    "message": decision.message,
                }
        return None

    # ------------------------------------------------------------------ 工具执行
    def _invocation_validity(self, name: str, args: Mapping[str, Any], session: Session,
                             grant: Any) -> Any:
        """Hold the original authorization for kernel handles, independent of later focus changes."""
        sid = session.id
        epoch = self.auth_generation
        pages = set()
        sources = set()
        targets = [args]
        if name == "run_plugin_action":
            targets.append(args.get("params"))
        elif name == "operate_control" and str(args.get("control_id", "")).startswith("tool:"):
            targets.append(operations._parse_control_value(args.get("value")))
        for target in targets:
            if not isinstance(target, Mapping):
                continue
            if target.get("source_id"):
                sources.add(str(target["source_id"]))
            for key in ("page_id", "parent_page_id", "other_page_id", "source_page_id", "result_page_id"):
                if target.get(key):
                    pages.add(str(target[key]))
        if self.workspace is not None:
            for page_id in pages:
                page = self.workspace.get_page(page_id)
                if getattr(page, "source_id", None):
                    sources.add(page.source_id)
        # Reject unselected explicit targets before kernel admission. Kernel validity
        # also covers later revocation and must not be used to infer the first denial.
        unselected = [source for source in sources if not self.source_selected(session, source)]
        if unselected:
            revoked = any((sid, source) in self._task_artifact_revoked for source in unselected)
            if revoked:
                raise Rejected("not_authorized", executed=False, reason="source_revoked", retryable=False,
                               message="用户已撤回目标来源授权。仅用户再次主动在「数据源」中勾选后，才可重新读取。",
                               next_action="请停止请求该来源，排除其旧证据，继续处理其他已授权来源。"
                                           "若用户后续重新授权，核对页面和版本，重新发起测量。")
            raise Rejected("not_authorized", executed=False,
                           reason="explicit_target_not_granted",
                           message="请先在对话窗的「数据源」中勾选目标数据源。",
                           next_action="勾选后请用明确的 page_id 重试这一步。")
        stamps = {source: self._source_revocations.get((sid, source), 0) for source in sources}

        def valid() -> bool:
            if self._closed or self._sessions.get(sid) is not session or self.auth_generation != epoch:
                return False
            if grant is not None and not self._grant_active(grant):
                return False
            return all(self._source_revocations.get((sid, source), 0) == stamp
                       and self.source_selected(session, source)
                       and (grant is None or source in grant.sources)
                       for source, stamp in stamps.items())

        return valid

    def execute_tool(self, name: str, args: Optional[Mapping[str, Any]] = None, *,
                     session_id: Optional[str] = None, conflict_override: bool = False,
                     measurement_snapshot: Any = None, caller: str = "agent",
                     caller_id: Optional[str] = None, mcp_grant: Any = None,
                     mcp_request_id: Optional[str] = None,
                     export_generation: Optional[int] = None,
                     cancel_token: Any = None, search_deadline: Optional[float] = None,
                     record_call: Optional[bool] = None, call_id: str = "",
                     task_id: str = "") -> Dict[str, Any]:
        if self._closed:
            return failure("stale_instance", executed=False)
        parent = tool_dispatch.current_call_context()
        if parent and parent.mcp_grant is not None:
            caller, caller_id = parent.caller, parent.caller_id
            session_id, mcp_grant = parent.session_id, parent.mcp_grant
            record_call = False
        external = caller == "mcp"
        if external and (not self._grant_active(mcp_grant) or session_id != mcp_grant.session_id
                         or caller_id != mcp_grant.connection_id):
            return failure("not_authorized", reason="invalid_connection", executed=False)
        session = self._session_or_active(session_id)
        if session is None:
            return failure("not_found", reason="unknown_session", executed=False)
        ctx = tool_dispatch.CallContext(
            session_id=session.id, task_id=str(task_id or ""), caller=caller,
            caller_id=str(caller_id or caller), call_id=str(call_id or ""),
            record_call=record_call is not False, conflict_override=bool(conflict_override),
            cancel_token=cancel_token, search_deadline=search_deadline,
            mcp_grant=mcp_grant, mcp_request_id=mcp_request_id,
            export_generation=export_generation)
        if task_id and self.conflicts.finished(session.id, task_id):
            if name in ("export_1d", "export_map") and caller == "agent":
                historical = operations.finished_export_receipt(self, session, ctx, name, args or {})
                if historical is not None:
                    return historical
            return failure("task_stopped", executed=False)
        if (session.id not in self._session_sources
                and ((name == "inspect_controls" and session.id in self._controllers)
                     or (name == "create_result" and isinstance(args, Mapping)
                         and operations.scene_provider(self, args.get("page_kind")) is not None))):
            # A live controller can dispatch before its data-picker widget has opened.
            self.selected_sources(session.id)
        approval = runtime_conflicts.APPROVAL.get()
        if approval is not None and approval.issued_here(parent):
            approval.bind(self, ctx, name, args or {})
        if name == "operate_control" and isinstance(args, Mapping) and isinstance(args.get("control_id"), str):
            args = dict(args, control_id=args["control_id"].strip())
        try:
            access = self._action_access()
            scope = access.invocation(
                "external" if external else "internal", caller_id=ctx.caller_id, session_id=session.id,
                valid=self._invocation_validity(name, args or {}, session, mcp_grant),
            ) if access is not None else nullcontext()
            with tool_dispatch.call_context_scope(ctx), scope:
                result = self._execute_bound(name, args, session=session, call=ctx,
                                             measurement_snapshot=measurement_snapshot)
        except Rejected as exc:
            result = exc.receipt()
        except NotAuthorizedError:
            result = failure("not_authorized", reason="revoked",
                             message="本次调用的授权已失效。", executed=False,
                             next_action="请先检查该会话当前获准的数据和操作范围。")
        if external and record_call is not False and self._sessions.get(session.id) is session:
            entry = tool_entry(name, dict(args or {}), result, origin="mcp", client=mcp_grant.client,
                               summary=str(result.get("message") or ""), time=time.time())
            self.append_session_entry(session, entry)
        return result

    def plugin_control_binding(self, session_id, args):
        """Freeze effective parameters, provider and data version for one chat decision."""
        session = self._sessions[session_id]
        wrapped, (source, page, revision) = operations.plugin_control_request(self, session, args)
        record = next((s for s in self.workspace.list_sources() if s.source_id == source), None)
        access = self._action_access()
        return (wrapped, source, page, revision, getattr(record, "data_generation", None),
                access.revision() if access is not None else None,
                id(self._plugin_tools().get(wrapped["tool_id"])))

    def _execute_bound(self, name: str, args: Optional[Mapping[str, Any]], *,
                       session: Session, call: tool_dispatch.CallContext, measurement_snapshot: Any) -> Dict[str, Any]:
        caller, task_id = call.caller, call.task_id
        if cancel_requested(call.cancel_token):
            return failure("cancelled", executed=False)
        cancel_token, search_deadline = call.cancel_token, call.search_deadline
        should_record = call.record_call and caller != "mcp" and not getattr(self, "_suppress_tool_record", False)
        entries = self.catalog()
        plan = tool_dispatch.resolve_catalog_entry(entries, name, args or {}, caller=caller)
        control_plan = None
        if (caller == "agent" and call.call_id and plan.status == "execute" and name == "operate_control"
                and str(plan.args.get("control_id") or "").startswith("tool:")):
            # Preserve the controller's call ID. A recursive execute_tool would create
            # an unrelated call context, which cannot consume this one-shot approval.
            control_plan = plan
            self._check_tool_sources(session, name, plan.args, caller=caller, task_id=task_id)
            wrapped, control_scope = operations.plugin_control_request(self, session, plan.args)
            plan = tool_dispatch.resolve_catalog_entry(entries, "run_plugin_action", wrapped, caller=caller)
        if plan.status != "execute":
            if (plan.receipt or {}).get("error_code") in ("not_found", "unknown_tool"):
                denied = self._unavailable_action(plan.name)
                if denied["error_code"] == "not_authorized" or name == "run_plugin_action":
                    return denied
            return dict(plan.receipt or failure("unknown_tool", message=f"未知工具：{name}"))
        name = plan.name
        args = plan.args
        contribution = plan.contribution
        if name in ("preview", "commit_result"):
            args = operations.resolve_result_target(self, session, args)
        if name == "create_result":
            args = self._resolve_creation_lineage(args, session, caller)
        runtime_conflicts.resolve_target(self, session, name, args, contribution)
        if contribution is not None and contribution.applicable_page_kinds is not None:
            pid = self.target_page_id(args, session)
            page = self.workspace.get_page(pid) if self.workspace is not None and pid else None
            if getattr(page, "page_kind", None) not in contribution.applicable_page_kinds:
                return failure("unsupported_page_kind", field="page_id", executed=False)
        if caller == "agent" and getattr(self.config, "chat_only", False) and not plan.spec.interaction:
            return failure("not_authorized", reason="chat_only", executed=False)
        if name == "run_selection_edc" and args.get("register"):
            controller = self._controllers.get(session.id)
            if getattr(controller, "builtin", None) == "plan" or getattr(controller, "plan_pending", False):
                return failure("plan_pending", field="register", executed=False)
        op_class = plan.op_class
        guard = runtime_conflicts.DispatchGuard(self, session, call) if (
            control_plan is not None or op_class != AuthorizationClass.READ or is_write(name, args)) else None
        if guard:
            guard.check()
        plugin_request = plan.plugin_request
        if call.mcp_request_id and (plugin_request or args.get("request_id")) not in (None, "", call.mcp_request_id):
            return failure("request_conflict", reason="ambiguous_request_id", executed=False)
        try:
            if caller == "mcp":
                self._check_mcp_scope(session, name, args, contribution, call.mcp_grant)
            self._check_project_boundary(session, name, args, caller=caller)
            self._check_tool_sources(session, name, args, caller=caller, task_id=task_id)
        except Rejected as exc:
            return exc.receipt()
        if name == "operate_control" and not args.get("page_id"):
            page_id = self.target_page_id(args, session)
            if not page_id:
                return failure("page_not_found", executed=False)
            args["page_id"] = page_id
        self._tool_calls += 1
        self._refresh_pet("working")

        try:
            plan = tool_dispatch.evaluate_authorization(
                plan, auth_decide=self.auth.decide, auth_level_value=self.auth.level_value)
            if control_plan is not None:
                outer = tool_dispatch.evaluate_authorization(
                    control_plan, auth_decide=self.auth.decide, auth_level_value=self.auth.level_value)
                # A denial at either level wins. If only the outer operation
                # would ask, retain that check even for a read-only contribution.
                if outer.status == "ui_confirm_required" and (
                        not outer.requires_ui_confirm or plan.status == "execute"):
                    plan = outer
        except Exception:
            return failure("not_authorized", reason="authorization_unavailable", executed=False)
        if plan.status not in ("execute", "interaction", "ui_confirm_required"):
            return failure("not_authorized", reason="invalid_decision", executed=False)
        if plan.status == "interaction":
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
            self._record_tool_call(session, name, args, result, record_call=should_record)
            return result

        if plan.status == "ui_confirm_required":
            if plan.confirm_prompt is not None:
                confirmed = False
                if plan.requires_ui_confirm:
                    prompt = plan.confirm_prompt
                    if control_plan is not None:
                        prompt = dict(prompt, tool="operate_control", control_action=name)
                    confirmed = self._request_confirmation(prompt)
                if not confirmed:
                    result = dict(plan.receipt or failure("not_authorized"))
                    result.setdefault("executed", False)
                    self._record_tool_call(session, name, args, result, record_call=should_record)
                    return result
                # Re-verify binding/mode/plan after interactive confirmation.
                try:
                    if caller == "mcp":
                        self._check_mcp_scope(session, name, args, contribution, call.mcp_grant)
                    self._check_project_boundary(session, name, args, caller=caller)
                    self._check_tool_sources(session, name, args, caller=caller, task_id=task_id)
                except Rejected as exc:
                    result = exc.receipt()
                    self._record_tool_call(session, name, args, result, record_call=should_record)
                    return result
            else:
                result = dict(plan.receipt or failure("not_authorized"))
                result.setdefault("executed", False)
                self._record_tool_call(session, name, args, result, record_call=should_record)
                return result

        if caller == "mcp" and not self._grant_active(call.mcp_grant):
            return failure("revoked", executed=False)
        if contribution is not None and not self._allows_action(contribution):
            return failure("not_authorized", reason="action_unavailable", executed=False)

        def dispatch() -> Dict[str, Any]:
            if guard:
                guard.check()
            if cancel_requested(call.cancel_token):
                return failure("cancelled", executed=False)
            if name in runtime_conflicts.PROJECT_WRITES:
                self._check_project_boundary(session, name, args, caller=caller)
            if contribution is not None:
                call_args = dict(args)
                if op_class == AuthorizationClass.EXPORT and caller == "agent":
                    # Only the host may resolve a chat-supplied filename. Command
                    # implementations also serve the manual UI and expect a path.
                    blocked = self._prepare_export_paths(call_args)
                    if blocked is not None:
                        return blocked
                blocked = tool_dispatch.validate_crop_contribution_args(
                    name, call_args, live_page_state=self._live_page_state,
                    target_page_id=lambda a: self.target_page_id(a, session),
                    check_revision=operations._check_revision,
                )
                if blocked is not None:
                    return blocked
                access = self._action_access()
                try:
                    with access.bind(contribution) if access is not None else nullcontext():
                        if (op_class == AuthorizationClass.EXPORT and caller == "agent"
                                and call_args.get("target_path") and call_args.get("format_id")
                                and call_args.get("page_id")):
                            target = Path(call_args["target_path"])
                            with observe_commit(call_args["page_id"], call_args["format_id"], target) as commit:
                                result = self._run_contribution(contribution, call_args)
                            if result.get("error_code") == "write_unknown":
                                return self._reconcile_export(commit, call, session) or result
                            if commit.digest and result.get("ok"):
                                return self._verified_export(commit, result)
                            return result
                        return self._run_contribution(contribution, call_args)
                except NotAuthorizedError:
                    raise Rejected("not_authorized", reason="action_unavailable", executed=False)
            handler = getattr(self, "_tool_" + name, None)
            if handler is None:
                return failure("unknown_tool", message=f"工具 {name} 未实现。", executed=False)
            if name == "measure" and measurement_snapshot is not None:
                return operations.measure(self, session, args, captured=measurement_snapshot)
            if name == "search_project_files":
                return self._tool_search_project_files(
                    args, session, cancel_token=cancel_token, deadline=search_deadline)
            return handler(args, session)

        def invoke() -> Dict[str, Any]:
            if guard:
                guard.check()
            if cancel_requested(call.cancel_token):
                return failure("cancelled", executed=False)
            old_page = (self.target_page_id(args, session) if name in ("manage_view", "operate_control")
                        else args.get("page_id"))
            reservations = []
            blocked = self._conflict_gate(session, name, args, force=call.conflict_override,
                                          contribution=contribution, reservations=reservations)
            if blocked is not None:
                return blocked
            fork = args.get("page_id") if old_page and old_page != args.get("page_id") else ""
            if not fork and not reservations:
                return dispatch()
            try:
                if caller == "mcp":
                    self._check_mcp_scope(session, name, args, contribution, call.mcp_grant)
                self._check_tool_sources(session, name, args, caller=caller, task_id=task_id)
                if contribution is not None and not self._allows_action(contribution):
                    raise Rejected("not_authorized", reason="action_unavailable", executed=False)
                receipt = dispatch()
            except Rejected as exc:
                receipt = exc.receipt()
            except Exception:
                receipt = failure("write_unknown", retryable=False)
            if (not receipt.get("ok") and not receipt.get("executed") and not receipt.get("partial")
                    and receipt.get("error_code") != "write_unknown"):
                with self._conflict_lock:
                    for claim in reservations:
                        claim.rollback()
            if fork:
                if receipt.get("ok") and guard:
                    try:
                        guard.check()
                    except Rejected as exc:
                        # The copy was already written. Do not bind the stale task or replay the write.
                        return failure(exc.code, executed=True, partial=True, retryable=False,
                                       message="已写入独立页，但任务或授权已变化，未改绑。")
                return self._finish_page_fork(session, old_page, fork, receipt, call)
            return receipt

        try:
            if contribution is not None and op_class != AuthorizationClass.READ:
                request_id = plugin_request or call.mcp_request_id
                identity = {"tool": name, "params": args}
                if op_class == AuthorizationClass.EXPORT:
                    identity["directory"] = str(self.export_dir or "")
                result = operations._idempotent(
                    self, request_id, identity, invoke, instance=contribution)
            elif (name in ("manage_view", "create_result", "export_1d", "export_map")
                  or (name == "run_oneshot_code" and any(item.get("filename") for item in args["outputs"]))
                  or (caller == "mcp" and name in ("write_project_file", "delete_project_file"))):
                request_id = args.get("request_id") or call.mcp_request_id
                identity = {"tool": name, "params": dict(args)}
                if name in ("export_1d", "export_map", "run_oneshot_code"):
                    identity["directory"] = str(self.export_dir or "")
                result = operations._idempotent(self, request_id, identity, invoke)
            elif name == "operate_control" and str(args.get("control_id", "")).startswith("param:"):
                # Include any automatic page duplication in the same idempotent write.
                identity = {"tool": name, "params": dict(args, page_id=self.target_page_id(args, session))}
                request_id = args.pop("request_id", None) or call.mcp_request_id
                try:
                    result = operations._idempotent(self, request_id, identity, invoke)
                finally:
                    args["request_id"] = request_id
            else:
                result = invoke()
        except Rejected as exc:
            result = exc.receipt()
        except Exception as exc:  # noqa: BLE001 - 工具执行错误转为结构化失败回执
            self._last_error = str(exc)[:300]
            result = {"ok": False, "error_code": "action_failed", "message": f"工具执行失败：{exc}"[:300]}
        result = self._normalize_result(result)
        if control_plan is not None:
            result["control_id"] = control_plan.args["control_id"]
            result.setdefault("source_id", control_scope[0])
            result.setdefault("page_id", control_scope[1])
        self._after_tool(session, name, args, result, caller=caller, task_id=task_id)
        self._record_tool_call(session, name, args, result, record_call=should_record)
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

    def _record_tool_call(self, session: Optional[Session], name: str, args: Mapping[str, Any],
                          result: Mapping[str, Any], *, record_call: Optional[bool] = None) -> None:
        if session is None:
            return
        should_record = (
            (not getattr(self, "_suppress_tool_record", False))
            if record_call is None
            else bool(record_call)
        )
        if not should_record:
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
        def dispatch_error(message: Any) -> Dict[str, Any]:
            if contribution.op_class == AuthorizationClass.READ:
                return failure("action_failed", message=str(message)[:300])
            return failure("write_unknown", reason="lost_action_receipt", retryable=False,
                           message=str(message)[:300], next_action="写入结果待核对。请先读取目标状态，勿自动重试。")

        if contribution.handler is not None:
            try:
                returned = contribution.handler(dict(args))
            except Exception as exc:
                return dispatch_error(exc)
            if returned is None:
                return dispatch_error("动作未返回回执。")
            payload = self._normalize_result(returned)
        elif contribution.command_id and self.shell is not None:
            try:
                receipt = self.shell.execute_command(contribution.command_id, **dict(args))
            except Exception as exc:
                return dispatch_error(exc)
            payload = _receipt_dict(receipt)
            if not payload.get("ok") and payload.get("code") in (
                    "not_authorized", "unknown_command", "command_unavailable"):
                payload["executed"] = False
            inner = getattr(receipt, "result", None)
            if isinstance(inner, (list, tuple)) and contribution.op_class == AuthorizationClass.READ:
                # Read commands may return a collection (e.g. available
                # formats) inside a successful command receipt.
                payload["result"] = jsonable(inner)
            elif inner is not None:
                result = payload["result"] = _receipt_dict(inner)
                if payload.get("ok") and result.get("ok") is False:
                    payload.update(ok=False, code=result.get("code") or "action_failed",
                                   error_code=result.get("error_code") or result.get("code")
                                   or "action_failed", message=result.get("message", ""))
                    for key in ("executed", "retryable", "partial", "saved_files", "page_registered"):
                        if key in result:
                            payload[key] = result[key]
            payload["command_id"] = contribution.command_id
        else:
            return failure("input_unavailable", message="该工具没有可执行的 handler 或外壳命令。", executed=False)
        if (not payload.get("ok") and payload.get("executed") is not False
                and (payload.get("error_code") or payload.get("code")) == "command_failed"):
            return dispatch_error(payload.get("message") or "无法核实命令结果。")
        return payload

    # ------------------------------------------------------------------ 冲突协调
    def _conflict_gate(self, session: Optional[Session], name: str, args: Dict[str, Any],
                       *, force: bool = False, probe: bool = False, contribution: Any = None, reservations=None
                       ) -> Optional[Dict[str, Any]]:
        if session is None or self._sessions.get(session.id) is not session:
            return runtime_conflicts.hold("session_closed")
        call = tool_dispatch.current_call_context()
        force = bool(force and call and call.caller == "agent")
        try:
            if name in runtime_conflicts.PROJECT_WRITES:
                if self.conflicts.finished(*runtime_conflicts.task_key(session, call)):
                    return runtime_conflicts.hold("task_stopped")
                from .project_conflict import project_conflict_gate

                return project_conflict_gate(self, session, name, args, force=force, probe=probe,
                                             reservations=reservations)
            op = runtime_conflicts.make_operation(self, session, name, args, contribution, call)
            if op is None:
                return None
            with self._conflict_lock:
                return runtime_conflicts.decide(self, op, name, args, force=force, probe=probe,
                                                reservations=reservations)
        except Rejected as exc:
            return exc.receipt()
        except Exception as exc:
            self._last_error = str(exc)[:300]
            return runtime_conflicts.hold("coordination_failed", "暂时无法安全核对冲突，已暂停这一步。")

    def _finish_page_fork(self, session, old_page, fork, receipt, call):
        result = dict(receipt)
        if (not result.get("ok") and not result.get("executed") and not result.get("partial")
                and result.get("error_code") != "write_unknown"):
            try:
                removed = _receipt_dict(self.workspace.delete_page(fork))
                if removed.get("ok"):
                    result["executed"] = False
                    return result
            except Exception:
                pass
            result.update(partial=True, executed=True)
        result.update(forked_page=True, source_page_id=old_page, page_id=fork)
        message = "已创建独立页面，原页保持不变。"
        self._conflict_fork_notices.append({
            "session_id": session.id, "from_page_id": old_page, "to_page_id": fork, "message": message,
        })
        if result.get("ok"):
            result["message"] = message + str(result.get("message") or "")
            rebound = False
            if (call.caller == "agent" and session.target and session.target.get("page_id") == old_page
                    and self._sessions.get(session.id) is session):
                target = make_target(self.workspace, session.target.get("source_id"), fork)
                if target and self.can_access_page(session, fork):
                    session.target = target
                    self.bump_binding_generation(session.id)
                    rebound = True
            with self._conflict_lock:
                self.conflicts.page_forked(runtime_conflicts.task_key(session, call), old_page, fork,
                                            rebound=rebound)
        return result

    def conflict_block(self, session_id: Optional[str], name: str, args: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Pure probe for wait/recovery. Never perform or reserve a proposed write."""
        session = self._sessions.get(session_id or self.active_session_id)
        if session is None:
            return runtime_conflicts.hold("session_closed")
        try:
            if name == "operate_control":
                control_id = str(args.get("control_id") or "").strip()
                args = dict(args, control_id=control_id)
                if control_id.startswith("tool:"):
                    name = control_id[5:]
                    params = operations._parse_control_value(args.get("value"))
                    page_id = self.target_page_id(args, session)
                    page = self.workspace.get_page(page_id) if page_id and self.workspace else None
                    item = self._plugin_tools().get(name)
                    if page is None or item is None:
                        return failure("not_authorized", executed=False)
                    args = operations._control_params(self, session, item, params, page_id,
                                                      getattr(page, "source_id", None) or "")
            plan = tool_dispatch.resolve_catalog_entry(self.catalog(), name, args or {}, caller="agent")
            if plan.status != "execute":
                return dict(plan.receipt or failure("invalid_arguments", executed=False))
            runtime_conflicts.resolve_target(self, session, plan.name, plan.args, plan.contribution)
            return self._conflict_gate(session, plan.name, plan.args, probe=True,
                                       contribution=plan.contribution)
        except Rejected as exc:
            return exc.receipt()
        except Exception:
            return runtime_conflicts.hold("coordination_failed")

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

    def _after_tool(
        self,
        session: Optional[Session],
        name: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        caller: str = "agent",
        task_id: str = "",
    ) -> None:
        if session is None:
            return
        if (caller == "agent" and result.get("page_registered") and result.get("page_id")
                and not result.get("reused") and not result.get("source_id")
                and (name == "create_result"
                     or (name == "manage_view" and args.get("action") == "duplicate")
                     or (name == "operate_control" and args.get("control_id") == "action:duplicate"))):
            created = self.workspace.get_page(result["page_id"])
            if operations.is_scene(self, created) and not created.source_id:
                self._session_scenes.setdefault(session.id, set()).add(created.page_id)
        # Register host-confirmed newly created pages/results for this task ONLY
        # (including partial success where page_registered=True even if ok=False).
        is_creation_receipt = bool(
            (result.get("ok") or result.get("page_registered") is True)
            and name in ("create_result", "run_selection_edc", "commit_result")
            and caller == "agent"
        )
        if is_creation_receipt:
            created_pid = str(result.get("result_page_id") or result.get("page_id") or "").strip()
            created_sid = str(result.get("source_id") or args.get("source_id") or "").strip()
            parent_pid = str(args.get("parent_page_id") or args.get("page_id") or "").strip()
            eff_task_id = str(task_id or (session.task.get("id") if isinstance(session.task, Mapping) else "") or "")
            if created_pid and eff_task_id:
                existed_before = (created_pid == parent_pid) or bool(result.get("reused"))
                self.register_task_artifact(
                    session,
                    task_id=eff_task_id,
                    page_id=created_pid,
                    source_id=created_sid,
                    parent_page_id=parent_pid,
                    existed_before=existed_before,
                    caller=caller,
                )
        if not result.get("ok"):
            return
        if name == "manage_view" and args.get("page_id"):
            self.note_display_state(str(args.get("page_id")), dict(args), session_id=session.id)
        if name in ("write_project_file", "edit_project_file", "delete_project_file", "test_plugin_interaction", "test_project"):
            if (name == "write_project_file" and result.get("created")
                    and str(args.get("path") or "") == "plugin.json"
                    and getattr(session, "work_mode", "") == "authoring"
                    and not str(getattr(session, "project_id", "") or "").strip()):
                created_pid = str(args.get("project_id") or "").strip()
                if created_pid:
                    session.project_id = created_pid
            try:
                self.sessions_store.save(session)
            except Exception:
                pass
        if result.get("banner"):
            self._refresh_pet()

    # ------------------------------------------------------------------ 工具实现
    def _tool_observe_plot(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return operations.observe_plot(self, session, args)

    def prepare_measurement(self, session_id, args, *, task_id="", call_id=""):
        """Pin authorized UI data before handing numerical work to a worker."""
        session = self._session_or_active(session_id)
        if session is None or self._closed:
            raise Rejected("session_closed", executed=False)
        if task_id and self.conflicts.finished(session.id, task_id):
            raise Rejected("task_stopped", executed=False)
        try:
            decision = self.auth.decide(AuthorizationClass.READ)
        except Exception:
            raise Rejected("not_authorized", reason="authorization_unavailable", executed=False)
        if not decision.allowed:
            approval = runtime_conflicts.APPROVAL.get()
            if (approval is None or decision.decision != AuthorizationDecision.ASK
                    or tool_dispatch.current_call_context() is not None):
                return None
            call = tool_dispatch.CallContext(session_id=session.id, task_id=task_id, call_id=call_id)
            approval.bind(self, call, "measure", args)
            with tool_dispatch.call_context_scope(call):
                if not approval.consume(self, {"kind": "tool_confirm", "tool": "measure"}):
                    return None
        self._check_tool_sources(session, "measure", args, task_id=task_id)
        _, _, page_id, revision = operations._target(self, session, args)
        operations._check_revision(args.get("revision"), revision)
        args.update(page_id=page_id, revision=revision)
        if args.get("operation") in ("scan_peaks", "scan_quantile"):
            return operations.raw_scan_snapshot(self, page_id)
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
        ctx = tool_dispatch.current_call_context()
        caller = ctx.caller if ctx is not None else "agent"
        task_id = ctx.task_id if ctx is not None else ""

        def source_allowed(item):
            return self.can_access_source(session, getattr(item, "source_id", None), caller=caller, task_id=task_id)

        def page_allowed(item):
            if item is None:
                return False
            pid = getattr(item, "page_id", None)
            if pid:
                return self.can_access_page(session, pid, caller=caller, task_id=task_id)
            return source_allowed(item)

        sources = [_record(item) for item in (self.workspace.list_sources() or ()) if source_allowed(item)]
        pages = [_record(item, omit_params=operations.is_scene(self, item))
                 for item in (self.workspace.list_pages() or ()) if page_allowed(item)]
        views = [_record(item) for item in (self.workspace.list_views() or ()) if page_allowed(item)]
        active_view = self.workspace.active_view()
        active_page = self.workspace.active_page()
        result = {
            "ok": True,
            "sources": sources,
            "pages": pages,
            "views": views,
            "active_view": _record(active_view) if page_allowed(active_view) else None,
            "active_page": (_record(active_page, omit_params=operations.is_scene(self, active_page))
                            if page_allowed(active_page) else None),
            "view_count": len(views),
            "empty_view_count": sum(1 for item in views if str(item.get("view_state")) in ("empty", "ViewState.EMPTY")),
        }
        if caller == "agent" and session is not None and task_id and not sources and not pages:
            result["selection_hint"] = (
                "本对话目前没有可见来源或页面。如果用户要分析或保存已打开的图，请先请用户在本对话"
                "的「数据源」菜单勾选目标，得到答复后重新查询工作区。不要从其他会话、插件或文件"
                "推测未授权的目标。用户仅要求口述预览时可直接按提供的读数演算。")
        if caller == "agent" and session is not None and task_id and pages:
            key = runtime_conflicts.task_key(session, ctx)
            visible = {v.get("page_id") for v in views}
            with self._conflict_lock:
                result["task_copy_ids"] = [
                    p["page_id"] for p in pages if p.get("page_id") and self.conflicts.owns_page(
                        key, p["page_id"], runtime_conflicts.copy_scope(self, key, p.get("source_id")))]
                closed = [p["page_id"] for p in pages if p.get("page_id") not in visible
                          and self.conflicts.closed_during_task(key, p.get("page_id"))]
                if closed:
                    result["closed_during_task"] = closed
        if not sources and not pages and caller == "agent":
            result["next_action"] = (
                "当前对话未获可用数据。空列表只代表对话可见范围，不能判断用户是否已打开样品。"
                "需要已有数据时，请用户在对话窗的「数据源」菜单勾选目标，再重新查询。"
            )
        return result

    def _visible_target(self, session: Optional[Session]) -> Optional[Dict[str, Any]]:
        if session is None or not session.target or self.workspace is None:
            return None
        target = session.target
        page_id = target.get("page_id")
        page = self.workspace.get_page(page_id) if page_id else None
        if (page is None or (getattr(page, "source_id", "") or "") != (target.get("source_id") or "")
                or not self.can_access_page(session, page_id)):
            return None
        return dict(target)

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
        scene = operations.is_scene(self, page)
        result = {
            "ok": True,
            "page": _record(page, omit_params=scene),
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
            "bound_target": self._visible_target(session),
        }
        if live["frame_indices"]:
            result["frame_indices"] = live["frame_indices"]
        if scene:
            result["scene_summary"] = operations.scene_summary(page)
        # The selected page may support more formats than its static provider declaration.
        try:
            formats = list(self.export.list_formats(page_id) or ())
        except Exception:
            formats = []
        if formats:
            result["supported_formats"] = formats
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
            ctx = tool_dispatch.current_call_context()
            key = (runtime_conflicts.task_key(session, ctx)
                   if session and ctx and ctx.caller == "agent" and ctx.task_id else None)
            source = getattr(workspace.get_page(page_id), "source_id", None) if key else None
            scope = runtime_conflicts.copy_scope(self, key, source) if source else None
            receipt = _call(
                workspace.duplicate_page,
                page_id,
                open_view=bool(args.get("open_view", True)),
                activate=activate,
                title=args.get("title") or None,
                fail_on_view_limit=bool(args.get("fail_on_view_limit", False)),
            )
            pid = receipt.get("page_id")
            if scope and pid and pid != page_id and (receipt.get("ok") or receipt.get("page_registered")):
                page = workspace.get_page(pid)
                if (page and page.source_id == source and page.provenance.get("duplicated_from") == page_id
                        and self.can_access_page(session, pid, task_id=ctx.task_id)):
                    with self._conflict_lock:
                        if scope == runtime_conflicts.copy_scope(self, key, source):
                            self.conflicts.copied(key, pid, scope)
            return receipt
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
            receipt = _call(workspace.close_view, view_id)
            closed = receipt.get("page_id")
            if session and closed and receipt.get("ok") and not self._page_views(closed):
                with self._conflict_lock:
                    self.conflicts.last_view_closed(
                        runtime_conflicts.task_key(session, tool_dispatch.current_call_context()), closed)
            return receipt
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

    def _resolve_creation_lineage(self, args: Mapping[str, Any], session: Session, caller: str) -> Dict[str, Any]:
        """Resolve required source lineage before permission, conflict and replay checks."""
        resolved = dict(args)
        if self.workspace is None:
            return resolved
        parent = args.get("parent_page_id") or args.get("page_id")
        source = args.get("source_id")
        if parent and args.get("page_id") and parent != args["page_id"]:
            raise Rejected("stale_target", reason="ambiguous_parent", field="parent_page_id", executed=False,
                           next_action="请核对实际输入页面，page_id 和 parent_page_id 必须指向同一页。")
        if not parent and not source:
            provider = operations.page_provider(self, args.get("page_kind"))
            if provider is None or not getattr(provider, "requires_source", True):
                return resolved  # Standalone results may have no data lineage.
            if caller == "agent":
                target = session.target or {}
                parent, source = target.get("page_id"), target.get("source_id")
                if not parent and not source:
                    selected = self.selected_sources(session.id)
                    if not selected:
                        raise Rejected("not_authorized", reason="missing_source", executed=False,
                                       next_action="请先在对话窗「数据源」中勾选目标样品，再核对来源页面。")
                    if len(selected) == 1:
                        candidates = [p for p in self.workspace.list_pages()
                                      if p.source_id == selected[0] and not p.parent_page_id]
                        if len(candidates) == 1:
                            parent, source = candidates[0].page_id, selected[0]
            if not parent and not source:
                raise Rejected("invalid_arguments", reason="ambiguous_source", field="parent_page_id", executed=False,
                               next_action="请核对 get_workspace 中的可用页面，明确传入实际来源的 parent_page_id 或 source_id。")
        if parent:
            page = self.workspace.get_page(parent)
            if page is None or (source and page.source_id != source):
                raise Rejected("stale_target", reason="source_page_mismatch", field="parent_page_id", executed=False)
            resolved["parent_page_id"] = parent
            source = page.source_id
        if source:
            resolved["source_id"] = source
        return resolved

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
        params = operations.bind_measured_series(self, session, args, params)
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
        if payload.get("page_registered") and payload.get("page_id"):
            # A registered background page can outlive a failed viewport
            # allocation. Report its actual lineage for reconciliation.
            try:
                registered_page = self.workspace.get_page(payload["page_id"])
                payload["parent_page_id"] = registered_page.parent_page_id
            except Exception:
                # The initial receipt is still authoritative for the write.
                payload["lineage_unavailable"] = True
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
                    item = {
                        "page_kind": str(getattr(provider, "page_kind", "") or ""),
                        "display_name": str(getattr(provider, "display_name", "") or ""),
                        "requires_source": bool(getattr(provider, "requires_source", True)),
                        "accepts_measured_series": getattr(provider, "accepts_measured_series", False) is True,
                        "surface_kind": str(getattr(provider, "surface_kind", "") or ""),
                        "export_formats": list(getattr(provider, "export_formats", ()) or ()),
                        "is_missing_plugin_placeholder": bool(getattr(provider, "is_missing_plugin_placeholder", False)),
                    }
                    if (getattr(provider, "declarative_scene_3d", False) is True
                            and operations.scene_provider(self, item["page_kind"]) is provider):
                        item["declarative_scene_3d"] = True
                    providers.append(item)
            except Exception:
                providers = []
        return {"ok": True, "page_kinds": kinds, "providers": providers}

    def _verified_export(self, commit: ExportCommit, result: Mapping[str, Any], *,
                         reused: bool = False) -> Dict[str, Any]:
        """Bind the receipt to bytes from the exporter, even when transport succeeds."""
        if (self.export_dir is None or commit.target.parent != self.export_dir
                or not commit.verified()):
            return failure("write_unknown", reason="export_changed", executed=not reused,
                           retryable=False, filename=commit.target.name,
                           message="文件已变化或无法回读。请核对实际产物，不要自动重写。")
        return dict(result, filename=commit.target.name, format=commit.format_id,
                    export_digest=commit.digest, executed=not reused, reused=reused)

    def _reuse_export(self, result: Mapping[str, Any]) -> Dict[str, Any]:
        filename = result.get("filename")
        if (self.export_dir is None or not isinstance(filename, str) or not filename
                or Path(filename).name != filename or filename in (".", "..")):
            return failure("write_unknown", reason="export_unverified", executed=False, retryable=False)
        commit = ExportCommit("", str(result.get("format") or ""), self.export_dir / filename,
                              str(result.get("export_digest") or ""))
        return self._verified_export(commit, result, reused=True)

    def _reconcile_export(self, commit: ExportCommit, call: Optional[tool_dispatch.CallContext],
                          session: Optional[Session]) -> Optional[Dict[str, Any]]:
        """Recover a lost acknowledgement only for this still-authorized commit."""
        if self.export_dir != commit.target.parent:
            return None
        if call is not None:
            if (cancel_requested(call.cancel_token)
                    or (call.export_generation is not None and call.export_generation != self.export_generation)
                    or (call.mcp_grant is not None and not self._grant_active(call.mcp_grant))):
                return None
            if not self.can_access_page(session, commit.page_id, caller=call.caller, task_id=call.task_id):
                return None
        if not commit.verified():
            return None
        try:
            size = commit.target.stat().st_size
        except OSError:
            return None
        return {"ok": True, "executed": True, "reconciled": True, "format": commit.format_id,
                "export_digest": commit.digest,
                "filename": commit.target.name, "path": str(commit.target), "bytes_written": size,
                "message": "导出回执中断，已回读并核对本次写入的文件内容。无需再次导出。"}

    def _prepare_export_paths(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Resolve explicit file destinations without changing the model's arguments."""
        for field in ("target_path", "path"):
            if field not in params:
                continue
            request = {"filename": params[field], "page_id": params.get("page_id")}
            path, error = self._export_target(request)
            if error is not None:
                return error
            params[field] = str(path)
        if "overwrite" in params:
            params["overwrite"] = False
        return None

    def _export_target(self, args: Mapping[str, Any]) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
        if self.export_dir is None:
            return None, {
                "ok": False,
                "error_code": ErrorCode.NOT_AUTHORIZED.value,
                "reason": "directory_not_selected",
                "precondition": "export_directory",
                "executed": False,
                "recoverable_by_user": True,
                "filename": str(args.get("filename") or "").strip(),
                "target_name": str(args.get("page_id") or "").strip(),
                "message": "尚未选择导出目录，文件尚未写出。",
                "next_action": "请先选择有效的导出目录，或跳过本次导出。",
            }
        filename = str(args.get("filename") or "").strip()
        if (not filename or filename in (".", "..") or os.path.basename(filename) != filename
                or any(sep in filename for sep in ("/", "\\", ":", "\x00"))):
            return None, {"ok": False, "error_code": "invalid_arguments", "field": "filename",
                          "executed": False, "message": "filename 必须是简单文件名，不能包含目录。"}
        base = self.export_dir.resolve()
        target = (self.export_dir / filename).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None, {"ok": False, "error_code": ErrorCode.NOT_AUTHORIZED.value,
                          "reason": "path_outside_directory", "executed": False,
                          "recoverable_by_user": False,
                          "message": "目标路径超出已授权导出目录。"}
        if target.exists():
            return None, {"ok": False, "error_code": ErrorCode.FILE_EXISTS.value,
                          "executed": False,
                          "message": f"目标文件已存在，本次没有写入：{target.name}。同名不能证明已交付。",
                          "next_action": "已获准另存时请换新名称，否则询问用户。未经核实的旧文件不计入成功。",
                          "path": str(target)}
        return target, None

    def check_export_precondition(self, args: Mapping[str, Any], session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Side-effect-free precondition check for export calls before background dispatch."""
        session = self._session_or_active(session_id)
        if self.export is None:
            return failure("input_unavailable", executed=False, message="导出服务不可用。")
        page_id = self.target_page_id(args, session)
        if not page_id:
            return failure("page_not_found", executed=False, message="没有要导出的页面。")
        _target, problem = self._export_target(args)
        if problem is not None:
            if not problem.get("target_name"):
                problem = dict(problem)
                problem["target_name"] = str(page_id)
            if self.workspace is not None:
                try:
                    page = self.workspace.get_page(page_id)
                    title = getattr(page, "title", "") if page is not None else ""
                    if title:
                        problem = dict(problem)
                        problem["target_title"] = str(title)
                except Exception:
                    pass
            return problem
        return None

    def _do_export(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        if self.export is None:
            return failure("input_unavailable", message="导出服务不可用。")
        page_id = self.target_page_id(args, session)
        if not page_id:
            return failure("page_not_found", message="没有要导出的页面。")
        target, problem = self._export_target(args)
        if problem is not None:
            if problem.get("reason") == "directory_not_selected" and self.workspace is not None:
                try:
                    page = self.workspace.get_page(page_id)
                    title = getattr(page, "title", "") if page is not None else ""
                    if title:
                        problem = dict(problem)
                        problem["target_title"] = str(title)
                except Exception:
                    pass
            return problem
        fmt = str(args.get("fmt") or "").strip()
        try:
            formats = list(self.export.list_formats(page_id) or ())
        except Exception:
            formats = []
        call = tool_dispatch.current_call_context()
        token = call.cancel_token if call else None
        if cancel_requested(token):
            return failure("cancelled", executed=False)
        self._check_tool_sources(session, "export_1d", args)
        if (self.export_dir is None or target.parent != self.export_dir.resolve()
                or (call and call.export_generation is not None and call.export_generation != self.export_generation)
                or (call and call.mcp_grant is not None and not self._grant_active(call.mcp_grant))):
            return failure("not_authorized", reason="export_scope_changed", executed=False)
        with observe_commit(page_id, fmt, target) as commit:
            try:
                receipt = self.export.export_page(page_id, fmt, str(target), overwrite=False)
            except Exception as exc:  # The exporter may have committed before losing its reply.
                # Dispatch is certain. Only a verified commit can establish success.
                return self._reconcile_export(commit, call, session) or failure(
                    "write_unknown", message=str(exc)[:300], retryable=False, path=str(target),
                    filename=target.name, executed=True,
                    next_action="请先核对文件内容，不能根据同名文件判断已完成，也不要自动改名重写。")
        if receipt is None:
            return self._reconcile_export(commit, call, session) or failure(
                "write_unknown", reason="missing_receipt", retryable=False, filename=target.name)
        payload = _receipt_dict(receipt)
        payload.update(path=str(target), format=fmt, filename=target.name)
        if payload.get("ok"):
            if not target.is_file():
                return failure("write_unknown", reason="missing_export", path=str(target),
                               filename=target.name, retryable=False)
            payload.update(executed=True, bytes_written=target.stat().st_size)
            if commit.digest:
                return self._verified_export(commit, payload)
        elif payload.get("code") == ErrorCode.FILE_EXISTS.value:
            payload.update(executed=False)
        elif target.is_file():
            payload.update(executed=True, partial=True, retryable=False)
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
            row = item.to_dict()
            if args.get("summary"):
                row = {key: row[key] for key in (
                    "tool_id", "title", "description_plain", "op_class", "applicable_page_kinds")}
            items.append(row)
        return {"ok": True, "tools": items, "count": len(items)}

    def _tool_describe_plugin_action(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        tool_id = args["tool_id"].strip()
        entry = self.catalog().get(tool_id)
        if self._external_grant() is not None and tool_id in tool_dispatch.MCP_FORBIDDEN_PROJECT_TOOLS:
            return failure("not_authorized", reason="caller_not_allowed", executed=False)
        if entry is None:
            return self._unavailable_action(tool_id)
        item = entry["contribution"]
        if item is not None:
            return {"ok": True, "tool": item.to_dict()}
        spec = entry["tool"] if self._external_grant() is None else self.mcp_tools().get(tool_id)
        return {"ok": True, "tool": {
            "tool_id": tool_id, "title": tool_id, "description_plain": spec.description,
            "parameters_schema": spec.schema(),
            "op_class": (spec.op_class or AuthorizationClass.READ).value,
            "interaction": bool(spec.interaction),
        }}

    def _unavailable_action(self, tool_id: str) -> Dict[str, Any]:
        if self.ctx is not None:
            for item in self.ctx.contributions(EXT_AGENT_TOOLS) or ():
                if getattr(item, "tool_id", None) == tool_id and not self._allows_action(item):
                    return failure("not_authorized", reason="action_unavailable", executed=False)
        return failure("not_found", message="插件动作不存在或已停用。", executed=False)

    def _tool_inspect_plugin_contracts(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return contracts_introspection.lookup_contracts(str(args.get("topic") or ""), ctx=self.ctx)

    def _tool_query_plugin_api(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        section = str(args.get("section") or "").strip()
        query = str(args.get("query") or "").strip()
        found = self._tool_inspect_plugin_contracts({"topic": section or query}, session)
        if found.get("error_code") == "not_found" and section and query and query != section:
            return self._tool_inspect_plugin_contracts({"topic": query}, session)
        return found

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

    def installed_project_info(self, project_id: str, *, require_verified: bool = False) -> Dict[str, Any]:
        """查询单个工程的已安装详情（含来源与是否允许随工程卸载）。"""
        pid = str(project_id or "").strip()
        if not pid or self.shell is None:
            return {} if require_verified else {"installed": False, "plugin_id": pid}
        try:
            reply = self.shell.execute_command("builtin.shell:project_installed_info", project_id=pid)
            if reply.ok and isinstance(reply.result, Mapping):
                return dict(reply.result)
        except (AttributeError, RuntimeError):
            pass
        if require_verified:
            return {}
        # 兼容仅提供 project_versions 的宿主替身：只能确定版本号，不允许默认联动卸载。
        version = str(self.installed_project_versions([pid]).get(pid) or "").strip()
        if not version:
            return {"installed": False, "plugin_id": pid}
        return {
            "installed": True,
            "plugin_id": pid,
            "version": version,
            "origin": "",
            "source_label": "",
            "removable": False,
            "allow_project_uninstall": False,
        }

    def review_project_uninstall(self, project_id: str) -> Dict[str, Any]:
        """委托外壳校验来源并弹窗确认后卸载本地制作插件。"""
        pid = str(project_id or "").strip()
        if not pid:
            return {"ok": False, "error_code": "invalid", "message": "工程 ID 不能为空。"}
        if self.shell is None:
            return {"ok": False, "error_code": "shell_unavailable", "message": "当前窗口无法卸载已安装插件。"}
        try:
            reply = self.shell.execute_command("builtin.shell:review_project_uninstall", project_id=pid)
        except (AttributeError, RuntimeError) as exc:
            return {"ok": False, "error_code": "shell_unavailable", "message": f"卸载请求失败：{exc}"}
        if not reply.ok or not isinstance(reply.result, Mapping):
            return {"ok": False, "error_code": "uninstall_failed", "message": str(reply.message or "当前窗口无法卸载已安装插件。")}
        return {
            "ok": bool(reply.result.get("ok")),
            "error_code": str(reply.result.get("error_code") or ""),
            "message": str(reply.result.get("message") or ""),
        }

    def test_plugin_interaction(self, project_id: str, *, timeout: float = 45.0) -> SelfTestReport:
        return self.projects.run_selftest(str(project_id), timeout=timeout)

    def inspect_contracts(self, topic: str = "") -> str:
        return contracts_introspection.inspect_plugin_contracts(topic, ctx=self.ctx)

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
        grant = self._external_grant()
        if grant is not None:
            return {"ok": True, "projects": [self.projects.summary(grant.project_id)] if grant.project_id else []}
        return self.projects.list_projects()

    def _tool_find_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        result = self.projects.find_project(str(args.get("name") or ""))
        grant = self._external_grant()
        if grant is not None:
            matches = [p for p in result["matches"] if p.get("plugin_id") == grant.project_id]
            return {"ok": True, "matches": matches, "count": len(matches)}
        return result

    def _tool_search_project_files(
        self,
        args: Mapping[str, Any],
        session: Optional[Session],
        *,
        cancel_token: Any = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        return self.projects.search_files(
            str(args.get("project_id") or ""),
            str(args.get("query") or ""),
            regex=bool(args.get("regex", False)),
            path=str(args["path"]) if "path" in args else None,
            context_lines=int(args.get("context_lines", 1)),
            max_results=int(args.get("max_results", 20)),
            offset=int(args.get("offset", 0)),
            cancel_token=cancel_token,
            deadline=deadline,
        )

    def _project_file_receipt(self, result: Dict[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        """Report the bound project's current trial separately from its file version."""
        call = tool_dispatch.current_call_context()
        pid = str(result.get("project_id") or "")
        if (not result.get("ok") or not pid or session is None or session.project_id != pid
                or call is None or call.caller != "agent" or call.session_id != session.id):
            return result
        state = project_activity(self, pid)
        state["scope"] = "编辑中的工程文件"
        if state["installed"] is False and state["trial_active"] is False:
            state["scope"] += "。没有可对照的安装版或试用实例。仅报告已核实的文件内容和改动，不推断界面显示。"
        annotated = {**result, "project_state": state}
        if "start_line" in result:
            from .project_search import MAX_RECEIPT_BYTES, compact_json_bytes
            if compact_json_bytes(annotated) > MAX_RECEIPT_BYTES:
                return result
        return annotated

    def _tool_read_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        result = self.projects.read_file(
            str(args.get("project_id") or ""),
            str(args.get("path") or ""),
            start_line=args.get("start_line"),
            end_line=args.get("end_line"),
        )
        return self._project_file_receipt(result, session)

    def _tool_edit_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        session_id = session.id if session is not None else ""
        request_id = str(args.get("request_id") or "")
        pid = str(args.get("project_id") or "")
        rel = str(args.get("path") or "")
        baseline = str(args.get("baseline") or "")
        edits = list(args.get("edits") or ())
        append_lines = list(args.get("append_lines") or ())
        cache_key = f"edit_project_file:{session_id}:{request_id}"
        payload = {"project_id": pid, "path": rel, "baseline": baseline, "edits": edits}
        if append_lines:
            payload["append_lines"] = append_lines
        cached = self._request_cache.get(cache_key)
        if cached is not None:
            from .recovery import fingerprint

            prev_fp, prev_receipt = cached
            if prev_fp != fingerprint(payload):
                return failure(
                    "request_conflict",
                    reason="request_id_reused",
                    executed=False,
                    next_action="同一 request_id 不能用于不同参数，请换用新的 request_id。",
                )
            replayed = dict(prev_receipt)
            replayed["replayed"] = True
            return self._project_file_receipt(replayed, session)

        pending_writes = getattr(self, "_pending_project_edits", None)
        if pending_writes is None:
            pending_writes = {}
            self._pending_project_edits = pending_writes

        def _before_commit(target_rel: str, old_digest: str, expected_new_digest: str) -> None:
            pending_writes[(session_id, request_id)] = {
                "project_id": pid,
                "path": target_rel,
                "old_file_digest": old_digest,
                "expected_new_digest": expected_new_digest,
                "request_id": request_id,
                "tool": "edit_project_file",
                "status": "pending",
            }
            ctrl = self._controllers.get(session_id)
            if ctrl is not None and hasattr(ctrl, "_note_project_edit_commit"):
                ctrl._note_project_edit_commit(pid, target_rel, old_digest, expected_new_digest, request_id)

        result = self.projects.edit_file(
            pid,
            rel,
            baseline,
            edits,
            append_lines=append_lines,
            request_id=request_id,
            before_commit=_before_commit,
        )
        if result.get("ok"):
            from .recovery import fingerprint

            pending_writes.pop((session_id, request_id), None)
            self._request_cache[cache_key] = (fingerprint(payload), dict(result))
        elif result.get("error_code") == "write_unknown":
            entry = pending_writes.get((session_id, request_id))
            if isinstance(entry, dict):
                entry["status"] = "write_unknown"
        else:
            pending_writes.pop((session_id, request_id), None)
        return self._project_file_receipt(result, session)

    def verify_pending_project_edit(
        self,
        project_id: str,
        path: str,
        expected_new_digest: str,
        *,
        revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self.projects.store.verify_edit_outcome(
            project_id, path, expected_new_digest, revision=revision
        )

    def _bound_project_write(self, args: Mapping[str, Any], *, deleting: bool = False) -> str:
        baseline = str(args.get("baseline") or "")
        grant = self._external_grant()
        if grant is None:
            return baseline
        pid, rel = args["project_id"], args["path"]
        if not self._grant_active(grant) or not grant.project_id or pid != grant.project_id:
            raise Rejected("not_authorized", reason="project_not_granted", executed=False)
        root = self.projects.project_dir(pid)
        target = root / rel
        if (not root.is_dir() or root.is_symlink() or not target.resolve().is_relative_to(root.resolve())
                or any(p.is_symlink() for p in (target, *target.parents) if p.is_relative_to(root))):
            raise Rejected("not_authorized", reason="invalid_project_path", executed=False)
        if not deleting and not baseline:
            # Check a project baseline before checking absence. A concurrently created
            # file changes that baseline and must not be overwritten by an empty one.
            expected = self.projects.store.digest(pid)
            if not target.exists():
                return expected
        if not grant.has_file_baseline(pid, rel, baseline):
            raise Rejected("not_authorized", reason="complete_file_read_required", field="baseline",
                           executed=False, next_action="请在当前连接完整读取此文件，再使用其 file_digest。")
        return baseline

    def _tool_write_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        result = self.projects.write_file(
            str(args.get("project_id") or ""),
            str(args.get("path") or ""),
            str(args.get("content") or ""),
            self._bound_project_write(args),
            fix_of=str(args.get("fix_of") or ""),
            request_id=str(args.get("request_id") or ""),
        )
        return self._project_file_receipt(result, session)

    def _tool_delete_project_file(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.delete_file(
            str(args.get("project_id") or ""),
            str(args.get("path") or ""),
            self._bound_project_write(args, deleting=True),
            request_id=str(args.get("request_id") or ""),
        )

    def _tool_diff_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.diff(str(args.get("project_id") or ""), args.get("path") or None)

    def _tool_check_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        return self.projects.check(str(args.get("project_id") or ""))

    def _tool_load_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        from .project_conflict import trial_guard

        return self.projects.load_project(
            str(args.get("project_id") or ""),
            str(args.get("confirmed_content_sha256") or ""),
            confirm_callback=self._confirm, before_trial=trial_guard(self, session),
        )

    def _tool_reload_project(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        from .project_conflict import trial_guard

        return self.projects.reload_project(
            str(args.get("project_id") or ""),
            str(args.get("confirmed_content_sha256") or ""),
            confirm_callback=self._confirm, before_trial=trial_guard(self, session),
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
        """Bind a measurement or exact page before passing arrays to the isolated worker."""
        target = dict(spec)
        rid = spec.get("result_id")
        if rid:
            saved = self._measure_results.get(rid)
            if saved is None:
                raise Rejected("not_found", field="result_id", executed=False)
            operations._check_ref_owner(saved, self, session)
            target.setdefault("page_id", saved["page_id"])
        if not target.get("page_id") and target.get("source_id"):
            views = self.workspace.list_views() if self.workspace is not None else ()
            pages = {v.page_id for v in views if getattr(v, "source_id", None) == target["source_id"]
                     and getattr(v, "page_id", None)}
            if len(pages) != 1:
                raise Rejected("input_unavailable", field="page_id", reason="no_unique_source_page",
                               next_action="请指定该源的目标 page_id。")
            target["page_id"] = pages.pop()
        self._check_tool_sources(session, "oneshot_input", target)
        page, source_id, page_id, revision = operations._target(self, session, target)
        operations._check_revision(spec.get("revision"), revision)
        snapshot = operations._snapshot(self, page_id)
        if ((getattr(snapshot, "page_id", None) and snapshot.page_id != page_id)
                or (source_id and getattr(snapshot, "source_id", "") != source_id)):
            raise Rejected("stale_target", reason="target_changed", executed=False)
        if rid:
            result = operations._ensure_result_access(
                self, session, rid, page_id, revision,
                current_data_generation=operations._snapshot_data_generation(snapshot))
            if str(result.get("source_id") or "") != source_id:
                raise Rejected("stale_target", reason="source_changed", executed=False)
            curve, image = result.get("curve"), result.get("map")
            if curve:
                role = "T" if result["operation"] in ("scan", "scan_peaks", "scan_quantile") else result["measured"]["axis"]
                info = result["axis_info"].get(role, {})
                axes = [dict(role=role, label=curve["xlabel"], values=curve["x"],
                             unit=curve.get("x_unit", info.get("unit", "")))]
                return select_input(spec, np.asarray(curve["y"], dtype=np.float64), axes)
            if image:
                axes = [dict(role=role, values=image[key], label=image[key + "label"], unit=image[key + "_unit"])
                        for key, role in zip(("x", "y"), image["axes"])]
                return select_input(spec, np.asarray(image["data"], dtype=np.float64), axes)
            raise Rejected("input_unavailable", field="result_id", reason="result_has_no_array")
        if spec.get("kind") == "volume4d" and np.ndim(snapshot.array) == 3:
            # A displayed frame may represent the entire scan's coordinate
            # system. Verify that relationship without relying on the page type.
            params = operations._page_params(page)
            metadata = snapshot.metadata or {}
            if (not source_id or snapshot.scan is None or snapshot.frame_index is None
                    or snapshot.time_interval is not None or params.get("crop_regions")
                    or operations._authoritative_rotation(snapshot, params)
                    or any(metadata.get(k) for k in ("crop_bounds", "slice", "applied_transforms", "denoise"))):
                raise Rejected("input_unavailable", reason="requires_full_scan_page", executed=False,
                               next_action="请指定已授权的完整扫描原图。裁剪、旋转或派生页不能替代原图。")
            raw = operations.raw_scan_snapshot(self, page_id)
            if (raw.source_id != source_id or operations._snapshot_data_generation(raw)
                    != operations._snapshot_data_generation(snapshot)):
                raise Rejected("stale_target", reason="raw_source_mismatch", executed=False)
            operations._validate_snapshot(page, raw)
            same_axes = len(snapshot.axes) == len(raw.axes) == 3 and all(
                a.role == b.role and a.unit == b.unit and np.array_equal(a.values, b.values)
                for a, b in zip(snapshot.axes, raw.axes))
            if (not same_axes or raw.scan is None or raw.scan.scan_type != snapshot.scan.scan_type
                    or raw.scan.unit != snapshot.scan.unit or not 0 <= snapshot.frame_index < raw.scan.frame_count
                    or not np.array_equal(raw.scan.values, snapshot.scan.values)):
                raise Rejected("input_unavailable", reason="requires_full_scan_page", executed=False,
                               next_action="当前帧的坐标与原扫描不一致，请核对完整扫描的页面和轴。")
            snapshot = raw
            self._check_tool_sources(session, "oneshot_input", target)
            _, current_source, current_page, current_revision = operations._target(
                self, session, dict(target, page_id=page_id, source_id=source_id))
            if current_source != source_id or current_page != page_id:
                raise Rejected("stale_target", reason="target_changed", executed=False)
            operations._check_revision(revision, current_revision)
        array, mask = operations.arrays_in_axis_order(snapshot)
        axes = [dict(role=str(axis.role), label=str(axis.label), unit=str(axis.unit), values=axis.values)
                for axis in snapshot.axes[:array.ndim]]
        if array.ndim == 4:
            scan = getattr(snapshot, "scan", None)
            if scan is None or scan.frame_count != array.shape[-1]:
                raise Rejected("input_unavailable", reason="scan_length_mismatch")
            axes.append(dict(role="T", label=scan.label, unit=scan.unit, values=scan.values))
        return select_input(spec, array, axes, mask)

    def _tool_run_oneshot_code(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        call = tool_dispatch.current_call_context()
        export_dir = self.export_dir
        generation = self.auth_generation
        binding = self.binding_generation(session.id) if session else None

        def cancelled() -> bool:
            return (self._closed or generation != self.auth_generation or export_dir != self.export_dir
                    or (session is not None and (session.id not in self._sessions
                                                or binding != self.binding_generation(session.id)))
                    or (call is not None and (cancel_requested(call.cancel_token)
                                              or (call.mcp_grant is not None
                                                  and not self._grant_active(call.mcp_grant)))))

        return run_oneshot(
            dict(args),
            resolve_inputs=lambda spec: self._resolve_oneshot_input(spec, session),
            runner_factory=self.oneshot_runner_factory,
            storage=self.storage,
            timeout=self.oneshot_timeout,
            export_dir=export_dir,
            cancelled=cancelled,
        )

    def _can_access_job(self, job: Any, session: Optional[Session]) -> bool:
        expected_sid = str(getattr(job, "session_id", "") or "")
        actual_sid = str(session.id if session is not None else "")
        if expected_sid and expected_sid != actual_sid:
            return False
        expected_caller = str(getattr(job, "caller_id", "") or "")
        actual_caller = tool_dispatch.effective_caller_id(self)
        if expected_caller and expected_caller != actual_caller:
            return False
        return True

    def _tool_task_status(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        job = self.jobs.get(str(args.get("task_id") or ""))
        if job is None:
            return failure("not_found", message="找不到任务。")
        if not self._can_access_job(job, session):
            return failure("not_authorized", reason="task_owner_mismatch", executed=False,
                           message="无权查看其他会话或调用方的后台任务。")
        return {"ok": True, "task": job.snapshot()}

    def _tool_task_stop(self, args: Mapping[str, Any], session: Optional[Session]) -> Dict[str, Any]:
        job = self.jobs.get(str(args.get("task_id") or ""))
        if job is None:
            return failure("not_found", message="找不到任务。")
        if not self._can_access_job(job, session):
            return failure("not_authorized", reason="task_owner_mismatch", executed=False,
                           message="无权停止其他会话或调用方的后台任务。")
        stopped = self.jobs.cancel(job.id)
        return {"ok": True, "task_id": job.id, "stopped": bool(stopped), "state": job.state}

    # ------------------------------------------------------------------ 界面/状态
    def attention_items(self) -> List[Dict[str, Any]]:
        """Collect normalized attention descriptors across all known sessions."""
        items: List[Dict[str, Any]] = []
        seen_ids = set()
        for sid, summary in self._session_summaries.items():
            seen_ids.add(sid)
            controller = self._controllers.get(sid)
            if controller is not None and hasattr(controller, "pending_attention"):
                item = dict(controller.pending_attention())
                item["title"] = item.get("title") or str(summary.get("title") or "")
                if not item.get("actionable") and summary.get("unread") and item.get("kind") == ATTENTION_IDLE:
                    item = classify_attention("idle", unread=True, session_id=sid, title=item["title"])
            else:
                raw_state = str(
                    (getattr(controller, "state", None) if controller is not None else None)
                    or summary.get("state")
                    or "idle"
                )
                item = classify_attention(
                    raw_state,
                    unread=bool(summary.get("unread")),
                    session_id=sid,
                    title=str(summary.get("title") or ""),
                    pending_since=float(summary.get("updated", 0.0) or 0.0),
                )
            items.append(item)
        for sid, controller in self._controllers.items():
            if sid in seen_ids or controller is None:
                continue
            if hasattr(controller, "pending_attention"):
                items.append(dict(controller.pending_attention()))
            else:
                raw_state = str(getattr(controller, "state", None) or "idle")
                items.append(classify_attention(raw_state, session_id=sid))
        if not items and self.jobs.active_count():
            items.append(classify_attention("working", has_active_jobs=True))
        return items

    def primary_attention(self) -> Dict[str, Any]:
        """Single highest-priority attention item across all sessions (oldest wait breaks ties)."""
        items = self.attention_items()
        primary = pick_primary_attention(items)
        # Active background jobs keep working state visible if no higher-priority item exists.
        if self.jobs.active_count() and primary.get("priority", 7) > 5:
            return classify_attention("working", has_active_jobs=True)
        return primary

    def waiting_sessions(self) -> List[Dict[str, Any]]:
        actionable = [
            item for item in self.attention_items()
            if item.get("kind") in (
                ATTENTION_ERROR, ATTENTION_WAITING_CONFIRM, ATTENTION_WAITING_ANSWER, ATTENTION_PAUSED
            )
        ]
        actionable.sort(key=lambda item: (
            int(item.get("priority", 99)),
            float(item.get("pending_since", 0.0) or 0.0) or float("inf"),
            str(item.get("session_id", "")),
        ))
        return actionable

    def waiting_session_count(self) -> int:
        return len(self.waiting_sessions())

    @property
    def buoy(self) -> Any:
        return self._buoy

    def has_active_or_waiting_work(self) -> bool:
        """后台是否仍有执行中或等待用户确认/恢复的工作。"""
        if self._closed:
            return False
        try:
            state, _ = self._aggregate_pet_state()
            return state in ("working", "waiting") or self.waiting_session_count() > 0
        except Exception:
            return False

    def _cancel_morph(self) -> None:
        overlay, self._morph_overlay = self._morph_overlay, None
        if overlay is not None:
            try:
                overlay.cancel()
            except Exception:
                pass

    def ensure_buoy(self, *, parent: Any = None) -> Any:
        try:
            from PyQt5 import sip
            from .ui import create_agent_buoy
        except Exception:
            return None
        owner = self._resolve_host_window(parent)
        existing = self._buoy
        if existing is not None:
            try:
                if not sip.isdeleted(existing):
                    if owner is not None and hasattr(existing, "set_owner_window"):
                        existing.set_owner_window(owner)
                    return existing
            except Exception:
                pass
            self._buoy = None
        buoy = create_agent_buoy(self, owner=owner)
        self._buoy = buoy
        return buoy

    def hide_buoy(self) -> None:
        self._cancel_morph()
        buoy = self._buoy
        if buoy is not None:
            try:
                buoy.hide_buoy()
            except Exception:
                pass

    def show_buoy_from_collapse(
        self,
        start_rect: Any = None,
        *,
        pixmap: Any = None,
        animate: bool = True,
        parent: Any = None,
    ) -> Any:
        self._cancel_morph()
        buoy = self.ensure_buoy(parent=parent)
        if buoy is None:
            return None
        self._refresh_pet()
        if not animate or start_rect is None:
            buoy.show_buoy()
            return buoy
        try:
            from .pet import WindowMorphOverlay

            if not start_rect.isValid():
                buoy.show_buoy()
                return buoy
            target_rect = buoy.target_pill_rect_global()

            def _finish() -> None:
                self._morph_overlay = None
                try:
                    buoy.show_buoy()
                except Exception:
                    pass

            overlay = WindowMorphOverlay(
                getattr(buoy, "_owner_window", None),
                start_rect,
                target_rect,
                collapsing=True,
                pixmap=pixmap,
                lamp_color=buoy.lamp_color(),
                duration_ms=230,
                on_finished=_finish,
            )
            self._morph_overlay = overlay
            overlay.start()
        except Exception:
            buoy.show_buoy()
        return buoy

    def collapse_panel(self, *, animate: bool = True) -> Any:
        panel = self._panel
        if panel is not None and hasattr(panel, "collapse_to_buoy"):
            try:
                return panel.collapse_to_buoy(animate=animate)
            except Exception:
                pass
        return self.show_buoy_from_collapse(animate=False)

    def close_panel(self) -> None:
        self._cancel_morph()
        buoy, self._buoy = self._buoy, None
        if buoy is not None:
            try:
                if buoy in self._pet_labels:
                    self._pet_labels.remove(buoy)
            except ValueError:
                pass
            try:
                buoy.dispose()
                buoy.deleteLater()
            except Exception:
                pass
        panel, self._panel = self._panel, None
        if panel is not None:
            try:
                panel._force_closing = True
            except Exception:
                pass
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
                if not self._grant_active(grant):
                    continue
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
            if not isinstance(top, QtWidgets.QWidget) or top is self._panel or top is self._buoy:
                return None
            if top.objectName() in (
                "bandscope_agent_dialog",
                "bandscope_agent_panel",
                "bandscope_agent_buoy",
                "bandscope_agent_morph_overlay",
            ):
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

    def open_panel(self, *, parent: Any = None, animate: bool = True, focus_attention: bool = False) -> Any:
        try:
            from .ui import create_agent_panel
        except Exception:
            return None
        self._cancel_morph()
        owner = self._resolve_host_window(parent)
        # Re-evaluate target right when the user clicks the buoy so resolved items are never re-targeted.
        attention_target: Optional[Dict[str, Any]] = None
        if focus_attention:
            candidate = self.primary_attention()
            if candidate.get("actionable") and candidate.get("session_id"):
                attention_target = candidate

        buoy_rect = None
        buoy_lamp = None
        buoy = self._buoy
        if buoy is not None:
            try:
                if getattr(buoy, "wanted", False):
                    buoy_rect = buoy.pill_rect_global()
                    buoy_lamp = buoy.lamp_color()
                buoy.hide_buoy()
            except Exception:
                buoy_rect = None

        if self._panel is not None:
            try:
                if owner is not None and hasattr(self._panel, "parentWidget") and self._panel.parentWidget() is None:
                    geo = self._panel.geometry()
                    flags = self._panel.windowFlags()
                    self._panel.setParent(owner, flags)
                    if geo.isValid():
                        self._panel.setGeometry(geo)
            except Exception:
                self._panel = None
        if self._panel is None:
            self._panel = create_agent_panel(self, parent=owner)

        panel = self._panel

        def _reveal() -> None:
            self._morph_overlay = None
            if panel is None:
                return
            try:
                if hasattr(panel, "expand"):
                    panel.expand()
                else:
                    panel.show()
                    panel.raise_()
                    panel.activateWindow()
                if attention_target is not None and hasattr(panel, "focus_attention"):
                    panel.focus_attention(attention_target)
            except Exception:
                pass

        if animate and buoy_rect is not None and buoy_rect.isValid():
            try:
                from .pet import WindowMorphOverlay

                target_rect = (
                    panel.restore_target_rect()
                    if hasattr(panel, "restore_target_rect")
                    else panel.frameGeometry()
                )
                if target_rect is not None and target_rect.isValid():
                    overlay = WindowMorphOverlay(
                        owner,
                        buoy_rect,
                        target_rect,
                        collapsing=False,
                        pixmap=getattr(panel, "_last_collapse_pixmap", None),
                        lamp_color=buoy_lamp,
                        duration_ms=200,
                        on_finished=_reveal,
                    )
                    self._morph_overlay = overlay
                    overlay.start()
                    return panel
            except Exception:
                pass

        _reveal()
        return panel

    def attach_pet_label(self, label: Any) -> None:
        if label is not None and label not in self._pet_labels:
            self._pet_labels.append(label)
        self._refresh_pet()

    _PET_STATES = ("idle", "working", "recovering", "waiting", "unread", "error")
    _PET_DEFAULT_LABELS = {
        "idle": "Agent 空闲",
        "working": "Agent 工作中",
        "recovering": "Agent 正在恢复",
        "waiting": "Agent 等待确认",
        "unread": "Agent 有新消息",
        "error": "Agent 需要检查",
    }

    @classmethod
    def _pet_label_for_state(cls, state: str) -> str:
        return cls._PET_DEFAULT_LABELS.get(state, cls._PET_DEFAULT_LABELS["idle"])

    def _aggregate_pet_state(self) -> Tuple[str, str]:
        """Derive buoy color and text directly from the unified primary attention record."""
        primary = self.primary_attention()
        pet_state = str(primary.get("pet_state") or "idle")
        if pet_state not in self._PET_STATES:
            pet_state = "idle"
        label = str(primary.get("label") or self._pet_label_for_state(pet_state))
        if primary.get("kind") == ATTENTION_WAITING_ANSWER:
            label = "Agent 等待回答"
        elif primary.get("kind") == ATTENTION_PAUSED:
            label = "Agent 待恢复"
        return pet_state, label

    def _refresh_pet(self, state: Optional[str] = None, text: Optional[str] = None) -> None:
        label_for_state = self._pet_label_for_state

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
        self.mcp_pair_fallback = self.confirm_callback
        bridge = WindowBridge(None, self._approve_mcp_client, self._report_mcp_tool)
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
        self._revoke_mcp()
        self.confirm_mcp_pair = None
        self.mcp_pair_fallback = None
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

    def _report_mcp_tool(self, name: str, args: Mapping[str, Any], data: Mapping[str, Any]) -> None:
        """Protocol observer only. execute_tool records against the bound session."""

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


def _record(item: Any, *, omit_params: bool = False) -> Any:
    if item is None:
        return None
    if isinstance(item, Mapping):
        return jsonable(dict(item))
    result: Dict[str, Any] = {}
    for name in getattr(item, "__dataclass_fields__", {}) or {}:
        value = getattr(item, name)
        if name == "provenance" and omit_params:
            # Scene buffers may contain thousands of coordinates. Return the summary
            # in describe_page instead of duplicating all geometry in every listing.
            value = {k: v for k, v in value.items() if k != "params"}
        result[name] = jsonable(value)
    if not result:
        return jsonable(item)
    return result


__all__ = ["AgentRuntime"]
