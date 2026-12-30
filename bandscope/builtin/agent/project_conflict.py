"""插件工程的冲突分流。纯探测不占用工程，实际写入在通用授权之后执行。"""
from __future__ import annotations

import ast
import re
from typing import Any, Mapping

from bandscope.kernel.projects import ProjectError

from .conflicts import (
    ACTION_ALLOW, ACTION_FORK_DRAFT, EFFECT_PLUGIN_PROJECT, EFFECT_PLUGIN_TRIAL,
    REASON_SESSION_CLOSED, REASON_TASK_STOPPED, Operation,
)
from .jobs import cancel_requested
from .intent import explicit_line_append, read_only_project_request
from .runtime_conflicts import APPROVAL, DispatchGuard, task_key
from .tool_dispatch import current_call_context
from .tools import Rejected, failure


EDIT_TOOLS = frozenset({"write_project_file", "edit_project_file", "delete_project_file"})
TRIAL_TOOLS = frozenset({"load_project", "reload_project", "rollback_project"})
PROJECT_MUTATIONS = EDIT_TOOLS | TRIAL_TOOLS


def trial_guard(runtime, session):
    """确认回调可重入事件循环，许可只对进入回调前的任务、工程和授权有效。"""
    call = current_call_context()
    guard = DispatchGuard(runtime, session, call)
    original_task = task_key(session)
    bound = session.project_id
    mode = session.work_mode
    original_owner = runtime.projects.trial_owners.get(bound)
    access = runtime._action_access()
    valid = access.ticket() if access is not None else None

    def check():
        guard.check()
        if task_key(session) != original_task:
            raise Rejected("task_stopped", executed=False)
        if (call is not current_call_context() or session.project_id != bound or session.work_mode != mode
                or (valid and not valid()) or (call.caller == "agent" and getattr(runtime.config, "chat_only", False))):
            raise Rejected("not_authorized", reason="scope_changed", executed=False)
        if bound and runtime.projects.trial_owners.get(bound) is not original_owner:
            raise Rejected("content_changed", reason="trial_changed", executed=False)

    return check


def _other_trial(owner, status, session_id, call, peers):
    if not status.get("active"):
        return False
    if not owner or owner.session_id != session_id or owner.working_copy != status.get("working_copy"):
        return True
    if not owner.external:
        return getattr(call, "caller_id", "agent") != owner.caller_id or getattr(call, "mcp_grant", None) is not None
    # 旧连接在场时，其他连接即使同名也不能切换它的试用。撤销后，同会话
    # 重新配对者仅使用自己的授权与文件基线，绝不接收旧连接的读写凭据。
    return not call or call.mcp_grant is None or owner.caller_id in peers


def _blocked(decision):
    ended = decision.reason in (REASON_SESSION_CLOSED, REASON_TASK_STOPPED)
    return failure(
        decision.reason if ended else "conflict_hold", executed=False,
        reason=decision.reason, conflict_reason=decision.reason, requires_user=not ended,
        action=decision.action, conflict_action=decision.action,
        message=decision.message, next_action=decision.next_action,
    )


def _guard(runtime, session, op, call):
    """同时绑定会话对象和代次，撤销后重新选回同一工程也不能续用旧确认。"""
    generation = runtime.binding_generation(session.id)
    auth = runtime.auth_generation
    key = (op.session_id, op.task_id)
    task_generation = runtime.conflicts.end_generation(key)
    bound = session.project_id
    access = runtime._action_access()
    valid = access.ticket() if access is not None else None

    def check():
        if cancel_requested(call.cancel_token):
            raise ProjectError("cancelled", "已取消，不再保存草稿。")
        if runtime.conflicts.end_generation(key) != task_generation:
            raise ProjectError(REASON_TASK_STOPPED, "原任务已经停止，不再保存草稿。")
        if (runtime._closed or runtime._sessions.get(session.id) is not session or (valid and not valid())
                or runtime.auth_generation != auth or runtime.binding_generation(session.id) != generation
                or session.project_id != bound):
            raise ProjectError("revoked", "会话或授权已经改变，请重新核对作品。")
        if (getattr(runtime.config, "chat_only", False) or session.work_mode != "authoring"
                or bound != op.shared_key or call.caller != "agent" or call.mcp_grant is not None):
            raise ProjectError("not_authorized", "请在制作会话中选择原作品。外部连接不会获得新草稿权限。")
        state = runtime.conflicts.probe_project(op)
        if state.reason in (REASON_SESSION_CLOSED, REASON_TASK_STOPPED):
            raise ProjectError(state.reason, state.message)

    return check


def _switch_key(runtime, session, name, args, op, status, call):
    return (
        op.task_id, call.call_id, call.caller_id, name, op.shared_key, session.project_id,
        runtime.conflicts.end_generation((session.id, op.task_id)),
        runtime.binding_generation(session.id), runtime.auth_generation,
        status.get("working_copy"), status.get("content_sha256"),
        runtime.projects.store.digest(op.shared_key), args.get("request_id"),
    )


def _check_completion(projects, goal, args):
    """Catch a module replacement that would erase the interface requested for completion."""
    path = str(args.get("path") or "")
    if not (path.lower().endswith(".py") and path.casefold() in goal.casefold()
            and re.search(r"补全|补齐|补上实现|完善实现|\b(?:complete|fill in)\b", goal, re.I)):
        return None
    if re.search(r"重命名|改名|更名|删除|移除|重构|替换接口|\b(?:rename|remove|delete|refactor)\b", goal, re.I):
        return None

    def public(raw):
        tree = ast.parse(raw.decode("utf-8-sig"))
        return {(type(node), node.name) for node in tree.body if
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and not node.name.startswith("_")}

    try:
        from .projects import _edit_text
        _, raw, digest = projects.read_file_raw_checked(args["project_id"], path, ranged=True)
        if args.get("baseline") and args["baseline"] != digest:
            if "content" not in args or args["baseline"] != projects.store.digest(args["project_id"]):
                return None  # Let normal conflict handling deal with the stale baseline.
        original = public(raw)
        if not original:
            return None
        if "content" in args:
            candidate = args["content"].encode("utf8")
        else:
            candidate, _ = _edit_text(raw, args.get("edits", ()), args.get("append_lines", ()))
    except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError, ProjectError):
        return None  # Missing or unfinished source has no reliable interface to compare.
    try:
        if original.issubset(public(candidate)):
            return None
    except (SyntaxError, UnicodeError, ValueError, RecursionError):
        pass
    return failure("invalid_arguments", reason="incomplete_public_interface", executed=False,
                   field="content" if "content" in args else "edits",
                   message="本次要求补全现有文件。候选内容未保留可识别的原公开入口，原文件未修改。",
                   next_action="重新读取目标文件，按原函数名、签名和输入结构补全实现。需要改变接口时先征得用户同意。")


def project_conflict_gate(
    runtime: Any, session: Any, name: str, args: Mapping[str, Any], *, force: bool = False, probe: bool = False,
    reservations=None,
):
    """None 才能继续原操作。非空回执（含成功的草稿写入）须直接返回。"""
    if name not in PROJECT_MUTATIONS:
        return None
    pid = str(args.get("project_id") or "").strip()
    call = current_call_context()
    if session is None or not pid or (not probe and (not call or call.session_id != session.id)):
        return failure("not_authorized", reason="missing_project_context", executed=False)
    task = session.task if isinstance(session.task, Mapping) else {}
    if (call and call.caller == "agent" and call.task_id and call.task_id == task.get("id")
            and read_only_project_request(task.get("goal", ""))):
        return failure("not_authorized", reason="read_only_request", executed=False,
                       message="这次只查看作品，未写入或切换试用版本。",
                       next_action="先按本次要求展示内容。若要修改，请等用户明确说明。")
    if session.project_id and session.project_id != pid:
        return failure(
            "not_authorized", reason="project_mismatch", executed=False,
            message="当前对话已经绑定其他作品，未改动原工程。",
            next_action="请按当前绑定作品重新读取文件和摘要，再继续修改。",
        )
    projects = runtime.projects
    if (not probe and call.caller == "agent" and call.task_id and call.task_id == task.get("id")
            and session.project_id == pid and name in ("edit_project_file", "write_project_file")):
        line = explicit_line_append(task.get("goal", ""), str(args.get("path") or ""))
        if line:
            layout = projects.check_append_layout(args, line)
            if layout is not None:
                return layout
        completion = _check_completion(projects, str(task.get("goal") or ""), args)
        if completion is not None:
            return completion
    _, tid = task_key(session, call)
    coordinator = runtime.conflicts
    with projects.draft_lock:
        status = projects.trial.status(pid) or {}
        owner = projects.trial_owners.get(pid)
        grant = getattr(call, "mcp_grant", None)
        peers = frozenset()
        if grant is not None:
            if (grant.connection_id != call.caller_id or grant.session_id != session.id
                    or grant.project_id != pid or not runtime._grant_active(grant)):
                return failure("not_authorized", reason="invalid_connection", executed=False)
            peers = frozenset(g.connection_id for g in runtime.mcp_pairs_for(session.id) if g is not grant)
        op = Operation(
            session.id, tid, EFFECT_PLUGIN_PROJECT if name in EDIT_TOOLS else EFFECT_PLUGIN_TRIAL,
            shared_key=pid, other_trial=_other_trial(owner, status, session.id, call, peers),
            connection_id=grant.connection_id if grant is not None else "", peer_connections=peers,
        )
        with runtime._conflict_lock:
            decision = coordinator.probe_project(op)
        if probe:
            return None if decision.action == ACTION_ALLOW else _blocked(decision)
        if decision.reason in (REASON_SESSION_CLOSED, REASON_TASK_STOPPED):
            return _blocked(decision)
        if cancel_requested(call.cancel_token):
            return failure("cancelled", executed=False)
        if call.caller == "mcp" and (force or decision.action != ACTION_ALLOW):
            return failure(
                "not_authorized", reason="project_conflict", executed=False,
                message="原工程正在其他会话或连接中使用。此连接不能切换运行版本或取得新草稿的权限。",
            )
        if name in TRIAL_TOOLS and (force or decision.action != ACTION_ALLOW):
            try:
                stamp = _switch_key(runtime, session, name, args, op, status, call)
            except (ProjectError, OSError):
                return failure("not_found", executed=False, message="找不到待确认的插件工程。")
            previous = projects.pending_trial_switches.pop(session.id, None)
            permission = APPROVAL.get()
            # ask 档先答冲突卡，再答本次代码试用许可。只有同一条、同一内容的
            # 宿主许可可接续已答过的切换，不能让下一次调用继承它。
            if (not force and previous and previous[1] and permission is not None
                    and permission.call is call and previous[0] == stamp):
                return None
            if not force:
                projects.pending_trial_switches[session.id] = (stamp, False)
                return _blocked(decision)
            if previous != (stamp, False):
                return failure("content_changed", executed=False, message="工程或试用版本已变化，请重新确认。")
            if call.call_id and name in ("load_project", "reload_project") and permission is None:
                projects.pending_trial_switches[session.id] = (stamp, True)
            # 只准入刚确认的实例切换，调用方仍须执行试用授权及内容摘要检查。
            return None
        if decision.action == ACTION_ALLOW:
            with runtime._conflict_lock:
                decision = coordinator.decide(op, reservations=reservations)
            if decision.action == ACTION_ALLOW:
                return None
        if decision.action != ACTION_FORK_DRAFT or name not in EDIT_TOOLS:
            return _blocked(decision)
        check = _guard(runtime, session, op, call)
        try:
            receipt = projects.fork_draft(name, args, check_authority=check)
        except ProjectError as exc:
            return failure(exc.code, message=exc.message, executed=False, **exc.details)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return failure("invalid", executed=False, message=f"未保存草稿，原工程未修改。{str(exc)[:160]}")
        draft = receipt["project_id"]
        try:
            check()
        except ProjectError as exc:
            return failure(exc.code, executed=True, partial=True, project_id=draft, source_project_id=pid,
                           message="已保存独立草稿，授权变化后未切换作品。请核对制作目录。")
        # 不等客户端下次调用才检测。即使会话随后重新选回原工程，原连接也不能复活。
        runtime._revoke_mcp(session.id)
        session.project_id = draft
        runtime.bump_binding_generation(session.id)
        coordinator.decide(Operation(session.id, tid, EFFECT_PLUGIN_PROJECT, shared_key=draft))
        try:
            runtime.sessions_store.save(session)
        except Exception:
            return {**receipt, "ok": False, "partial": True, "error_code": "write_unknown",
                    "message": "草稿已创建，未能保存会话绑定，请重新核对作品后继续。"}
        return receipt
