"""Resolve concrete tool targets and isolate page-local writes before dispatch."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from bandscope.contracts.agent import AuthorizationClass

from . import operations, tool_dispatch
from .conflicts import (
    ACTION_ALLOW, ACTION_ASK, ACTION_FORK, ACTION_PAUSE_ASK, ACTION_RENAME,
    EFFECT_CREATE, EFFECT_DATA, EFFECT_DISPLAY, EFFECT_EXPORT, EFFECT_VIEW,
    ConflictCoordinator, Operation, _canonical,
)
from .jobs import cancel_requested
from .tools import Rejected, failure


PROJECT_WRITES = frozenset({
    "write_project_file", "edit_project_file", "delete_project_file",
    "load_project", "reload_project", "rollback_project",
})


def family(name):
    """Both legacy dot IDs and v2 colon IDs are in use by built-in providers."""
    return str(name).replace(":", ".").rsplit(".", 1)[0]


def task_key(session, call=None):
    task = session.task if isinstance(session.task, Mapping) else {}
    current = task.get("id") if task.get("state") not in ("done", "stopped") else None
    return (session.id, str((call.task_id if call else "") or current or session.id))


def copy_scope(runtime, key, source_id):
    """A page copy is a conflict hint, never a grant to read that page."""
    return (source_id, runtime.auth_generation, runtime._source_revocations.get((key[0], source_id), 0),
            getattr(runtime._sessions.get(key[0]), "recipient_key", ""),
            runtime.conflicts.end_generation(key))


class RuntimeCoordinator(ConflictCoordinator):
    """Keep a source writer exclusive even when the other operation can copy a page.

    These markers live in the same task as the regular data claim, so task/session
    release always removes them together. Roll back only the operation's own claim.
    """

    def __init__(self):
        super().__init__()
        self._end_generations = {}
        self._task_copies = {}
        self._closed_pages = {}

    def _drop_task(self, key, *, mark_ended):
        self._task_copies.pop(key, None)
        self._closed_pages.pop(key, None)
        if mark_ended:
            self._end_generations[key] = self.end_generation(key) + 1
        return super()._drop_task(key, mark_ended=mark_ended)

    def end_generation(self, key):
        return self._end_generations.get(key, 0)

    def finished(self, session_id, task_id):
        return (session_id, task_id) in self._ended_tasks

    def copied(self, key, page_id, scope):
        if key in self._tasks:
            self._task_copies.setdefault(key, {})[page_id] = scope

    def owns_page(self, key, page_id, scope):
        return self._task_copies.get(key, {}).get(page_id) == scope

    def other_task_copy(self, key, page_id):
        return any(other[0] != key[0] and page_id in owned for other, owned in self._task_copies.items())

    def last_view_closed(self, key, page_id):
        for active in self._tasks:
            if active[0] != key[0]:
                self._closed_pages.setdefault(active, set()).add(page_id)

    def closed_during_task(self, key, page_id):
        return page_id in self._closed_pages.get(key, ())

    def page_forked(self, key, original, fork, *, rebound):
        task = self._tasks.get(key)
        if task is None:
            return
        # A page without an open view is still a live result for this task.
        task.display_writes[fork] = _canonical({"forked_from": original})
        if rebound and task.page_id == original:
            task.page_id = fork

    def protects(self, op, pages, whole_source):
        """Check every page that would disappear, including invisible descendants."""
        for key, task in self._tasks.items():
            if task.session_id == op.session_id:
                continue
            if (task.page_id in pages or pages.intersection(task.display_writes)
                    or pages.intersection(self._task_copies.get(key, ()))
                    or any("copy:" + page in task.data_claims for page in pages)):
                return True
            if whole_source and (task.source_id == op.source_id or "source:" + op.source_id in task.data_claims):
                return True
        return False

    def reserve(self, op, name):
        if op.effect != EFFECT_DATA:
            return None
        task = self._tasks[(op.session_id, op.task_id)]
        target = op.shared_key
        scope = "mode:" + target
        owner = "copy:" + op.page_id
        before = {k: task.data_claims.get(k) for k in (target, scope)}
        other_modes = [t.data_claims[scope] for t in self._tasks.values()
                       if t.session_id != op.session_id and scope in t.data_claims]
        same_page_writer = any("write:" + op.page_id in t.data_claims for t in self._tasks.values()
                               if t.session_id != op.session_id)
        source_level = family(name) == "builtin.calibration" or not op.page_id
        return DataClaim(task.data_claims, target, scope, before, source_level,
                         "source" in other_modes, task.data_claims.get(owner) == target, same_page_writer)


@dataclass
class DataClaim:
    claims: dict
    target: str
    scope: str
    before: dict
    source_level: bool
    other_source_writer: bool
    owns_copy: bool
    same_page_writer: bool
    current: Any = None

    def keep(self, op, fork):
        if not self.source_level and op.page_id:
            name = "write:" + (fork or op.page_id)
            self.before[name] = self.claims.get(name)
            self.claims[name] = self.target
        if fork:
            key = "copy:" + fork
            self.before[key] = None
            self.claims[key] = self.target
        self.claims[self.target] = _canonical(op.payload)
        self.claims[self.scope] = "source" if self.source_level or self.before[self.scope] == "source" else "page"
        self.current = {k: self.claims.get(k) for k in self.before}

    def rollback(self):
        if self.current is not None and all(self.claims.get(k) == v for k, v in self.current.items()):
            for k, old in self.before.items():
                if old is None:
                    self.claims.pop(k, None)
                else:
                    self.claims[k] = old


class DispatchGuard:
    """Capture task and permission epochs across re-entrant host calls."""

    def __init__(self, runtime, session, call):
        self.runtime = runtime
        self.session = session
        self.call = call
        self.key = task_key(session, call)
        self.task = runtime.conflicts.end_generation(self.key)
        self.binding = runtime.binding_generation(session.id)
        self.auth = runtime.auth_generation

    def check(self):
        runtime, call = self.runtime, self.call
        if cancel_requested(call.cancel_token):
            raise Rejected("cancelled", executed=False)
        if runtime._closed or runtime._sessions.get(self.session.id) is not self.session:
            raise Rejected("session_closed", executed=False)
        if (runtime.conflicts.finished(*self.key)
                or runtime.conflicts.end_generation(self.key) != self.task):
            raise Rejected("task_stopped", executed=False)
        if (runtime.binding_generation(self.session.id) != self.binding
                or runtime.auth_generation != self.auth
                or (call.mcp_grant is not None and not runtime._grant_active(call.mcp_grant))):
            raise Rejected("not_authorized", reason="scope_changed", executed=False,
                           next_action="本次授权或绑定已变化，请先重新核对目标。")


@dataclass
class Approval:
    runtime: Any
    session_id: str
    task_id: str
    call_id: str
    name: str
    args: dict
    generation: int
    call: Any = None
    used: bool = False
    parent: Any = None

    def issued_here(self, parent) -> bool:
        # Qt may deliver a second chat's explicit decision from a nested event
        # loop. Never reuse an outer grant, including for a matching tool.
        if self.parent is not parent or self.used or self.call is not None:
            return False
        if parent is None:
            return True
        return (parent.caller == "agent" and parent.mcp_grant is None
                and bool(parent.session_id) and parent.session_id != self.session_id)

    def bind(self, runtime, call, name, args):
        if (self.call is None and runtime is self.runtime and call.caller == "agent"
                and self.call_id and self.call_id == call.call_id
                and self.session_id == call.session_id and self.task_id == call.task_id
                and self.name == name and self.args == args):
            self.call = call

    def consume(self, runtime, prompt):
        call = tool_dispatch.current_call_context()
        if (not call or self.used or self.call is not call or runtime is not self.runtime
                or runtime.auth_generation != self.generation):
            return False
        if prompt.get("kind") == "plugin_trial_confirm":
            if (self.name not in ("load_project", "reload_project")
                    or self.args.get("project_id") != prompt.get("project_id")
                    or not prompt.get("content_sha256")
                    or self.args.get("confirmed_content_sha256") != prompt["content_sha256"]):
                return False
        elif prompt.get("kind") == "tool_confirm":
            tool = self.args.get("tool_id") if self.name == "run_plugin_action" else self.name
            if prompt.get("tool") != tool:
                return False
            control = str(self.args.get("control_id") or "").strip()
            if self.name == "operate_control" and control.startswith("tool:"):
                if prompt.get("control_action") != control[5:]:
                    return False
        else:
            return False
        self.used = True
        return True


APPROVAL = ContextVar("agent_one_time_approval", default=None)


@contextmanager
def approved_tool_call(runtime, *, session_id, task_id, call_id, name, args):
    approval = Approval(runtime, session_id, task_id, call_id, name,
                        copy.deepcopy(dict(args)), runtime.auth_generation,
                        parent=tool_dispatch.current_call_context())
    token = APPROVAL.set(approval)
    try:
        yield
    finally:
        approval.used = True
        APPROVAL.reset(token)


def resolve_target(runtime, session, name, args, contribution):
    """Resolve once, before a modal callback can change the active page."""
    if name == "manage_view":
        action = args.get("action")
        if action in ("rename", "delete_page", "duplicate", "new", "open", "activate_page", "bind"):
            page_id = runtime.target_page_id(args, session)
            page = runtime.workspace.get_page(page_id) if page_id and runtime.workspace else None
            if page is None:
                raise Rejected("page_not_found", executed=False)
            if args.get("source_id") and args["source_id"] != page.source_id:
                raise Rejected("stale_target", field="source_id", executed=False)
            if args.get("view_id") and action != "bind":
                if not any(v.view_id == args["view_id"] and v.page_id == page_id
                           for v in runtime.workspace.list_views()):
                    raise Rejected("stale_target", field="view_id", executed=False)
            args["page_id"] = page_id
        if (action in ("bind", "close", "swap", "activate_view", "zoom", "unzoom", "refresh")
                and not args.get("view_id") and runtime.workspace is not None):
            view = runtime.workspace.active_view()
            if view and view.view_id:
                args["view_id"] = view.view_id
        if action == "close" and args.get("page_id") and runtime.workspace is not None:
            if not any(v.view_id == args.get("view_id") and v.page_id == args["page_id"]
                       for v in runtime.workspace.list_views()):
                raise Rejected("stale_target", field="view_id", executed=False,
                               next_action="核对同一目标页的 view_id，不能改关其他页面。")
        return
    provider = family(name)
    if contribution is None or provider not in {
        "builtin.denoise", "builtin.calibration", "builtin.local_enhancement",
        "builtin.display_controls", "builtin.crop_selection",
    }:
        return
    if args.get("page_id") or args.get("source_id") or args.get("view_id"):
        return
    if provider == "builtin.calibration" and name.endswith(
            ("preview_calibration", "request_calibration_commit", "cancel_calibration")):
        return  # The host requires an explicit candidate target, never infer one.
    fields = (contribution.parameters_schema or {}).get("properties") or {}
    if "page_id" in fields:
        page_id = runtime.target_page_id(args, session)
        if page_id:
            args["page_id"] = page_id
    elif (contribution.op_class != AuthorizationClass.READ and runtime.workspace is not None):
        # Active-only legacy handlers cannot be rebound with a synthetic page_id.
        current = runtime.workspace.active_page()
        active = getattr(current, "page_id", None)
        selected = runtime.target_page_id(args, session)
        if active != selected or not active:
            raise Rejected("stale_target", reason="active_page_mismatch", executed=False,
                           next_action="先切换到本次会话绑定的页面，再重试这一步。")
        if not runtime.can_access_page(session, active):
            raise Rejected("not_authorized", reason="implicit_target_not_granted", executed=False,
                           next_action="请先选择获准使用的数据页。")


def make_operation(runtime, session, name, args, contribution, call):
    """Build a claim from the effective schema and actual resource, never window focus alone."""
    effect = ""
    shared_key = ""
    auto = False
    provider = family(name)
    control = str(args.get("control_id") or "").strip()
    if name == "manage_view":
        effect = EFFECT_DISPLAY if args.get("action") in ("rename", "delete_page") else EFFECT_VIEW
    elif name == "operate_control" and control.startswith("param:"):
        effect = EFFECT_DATA if any(word in control.lower() for word in (
            "denoise", "去噪", "background", "enhance", "calibrat")) else EFFECT_DISPLAY
    elif name in ("create_result", "commit_result") or (name == "run_selection_edc" and args.get("register")):
        effect = EFFECT_CREATE
    elif name in ("export_1d", "export_map"):
        effect = EFFECT_EXPORT
        shared_key = str(args.get("filename") or "")
        auto = True
    elif contribution is not None and contribution.op_class != AuthorizationClass.READ:
        if contribution.op_class == AuthorizationClass.EXPORT:
            effect = EFFECT_EXPORT
            shared_key = str(args.get("target_path") or args.get("path") or "")
        elif provider in ("builtin.denoise", "builtin.calibration", "builtin.local_enhancement"):
            effect = EFFECT_DATA
        elif provider in ("builtin.crop_selection", "builtin.display_controls"):
            effect = EFFECT_DISPLAY
        elif provider in ("builtin.slicing", "builtin.spectral_analysis"):
            effect = EFFECT_CREATE
    if not effect:
        return None

    source_id = str(args.get("source_id") or "")
    page_id = str(args.get("page_id") or "")
    if not page_id and args.get("view_id") and runtime.workspace is not None:
        view = next((v for v in runtime.workspace.list_views() if v.view_id == args["view_id"]), None)
        if view is None:
            raise Rejected("view_not_found", executed=False)
        page_id = str(view.page_id or "")
    if not page_id and not source_id and effect in (EFFECT_DATA, EFFECT_DISPLAY):
        page_id = runtime.target_page_id(args, session) or ""
    if page_id and runtime.workspace is not None and effect in (EFFECT_DATA, EFFECT_DISPLAY):
        page = runtime.workspace.get_page(page_id)
        actual = str(getattr(page, "source_id", "") or "")
        if page is None or (source_id and actual != source_id):
            raise Rejected("stale_target", field="page_id", executed=False)
        source_id = actual
    if effect == EFFECT_DATA:
        if not source_id and not page_id:
            raise Rejected("stale_target", reason="missing_data_target", executed=False)
        shared_key = "source:" + source_id if source_id else "page:" + page_id
    params = {k: v for k, v in args.items() if k not in (
        "page_id", "view_id", "source_id", "request_id", "revision")}
    sid, tid = task_key(session, call)
    return Operation(session_id=sid, task_id=tid, source_id=source_id, page_id=page_id,
                     effect=effect, shared_key=shared_key, auto_name=auto,
                     payload={"tool_id": name.replace(":", "."), "params": params})


def hold(reason, message="", *, action=ACTION_PAUSE_ASK, next_action=""):
    stopped = reason in ("task_stopped", "session_closed")
    message = message or "无法安全地隔离这一步，已暂停该操作。"
    return failure(reason if stopped else "conflict_hold",
                   reason=reason, conflict_reason=reason, action=action, conflict_action=action,
                   executed=False, requires_user=not stopped, message=message, hint=message,
                   next_action=next_action or "只暂停这一步，等待冲突解除或跳过；其他独立操作可继续。")


def can_fork(name, args, op):
    if not op.page_id or args.get("view_id"):
        return False
    if name == "manage_view":
        return args.get("action") == "rename"
    if name == "operate_control":
        return str(args.get("control_id") or "").startswith("param:")
    return family(name) == "builtin.denoise" and args.get("page_id") == op.page_id


def deletion_scope(runtime, op):
    """Deleting a root closes its whole source. A normal delete removes its subtree."""
    records = {p.page_id: p for p in runtime.workspace.list_pages()}
    target = records.get(op.page_id)
    if not target:
        raise Rejected("page_not_found", executed=False)
    whole_source = bool(op.source_id and target.provenance.get("root_page") is True)
    children = {}
    for page in records.values():
        children.setdefault(page.parent_page_id, []).append(page.page_id)
    stack = ([pid for pid, p in records.items() if p.source_id == op.source_id]
             if whole_source else [op.page_id])
    session = runtime._sessions.get(op.session_id)
    call = tool_dispatch.current_call_context()
    pages = set()
    while stack:
        page_id = stack.pop()
        if page_id in pages:
            continue
        if not runtime.can_access_page(session, page_id, caller=call.caller if call else "agent",
                                       task_id=op.task_id):
            raise Rejected("not_authorized", reason="cascade_not_granted", executed=False)
        pages.add(page_id)
        stack.extend(children.get(page_id, ()))
    return pages, whole_source


def decide(runtime, op, name, args, *, force, probe, reservations):
    """Polling uses an isolated coordinator. No real claims or workspace writes."""
    coordinator = copy.deepcopy(runtime.conflicts) if probe else runtime.conflicts
    key = (op.session_id, op.task_id)
    if coordinator.finished(*key):
        return hold("task_stopped")
    # Closing a viewport does not pin the underlying page for display edits.
    closing = name == "manage_view" and args.get("action") == "close"
    if not coordinator.ensure_task(*key, {"source_id": op.source_id, "page_id": "" if closing else op.page_id}):
        return hold("session_closed")
    opening = name == "manage_view" and args.get("action") in ("open", "new", "bind")
    if (not force and opening and coordinator.closed_during_task(key, op.page_id)
            and not any(v.page_id == op.page_id for v in runtime.workspace.list_views())):
        return hold("view_closed_during_task", "另一个会话刚刚关闭此页的最后一个视图。要重新打开吗？",
                    next_action="仅检查页面请用 describe_page。需要重新打开时请先取得用户确认。")
    if (not force and closing and coordinator.other_task_copy(key, op.page_id)
            and sum(v.page_id == op.page_id for v in runtime.workspace.list_views()) == 1):
        return hold("view_in_use", "另一个会话正在处理这个副本。仍要关闭它的最后一个视图吗？",
                    next_action="请只关闭用户明确指定的视图，不能扩展至同源的其他页面。")
    if name == "manage_view" and args.get("action") == "delete_page":
        pages, whole_source = deletion_scope(runtime, op)
        if coordinator.protects(op, pages, whole_source):
            message = ("关闭数据源会移除其他会话正在使用的页面。" if whole_source
                       else "删除此页会移除其他会话正在使用的页面。")
            return hold("page_in_use", message + "请等相关任务结束或跳过删除。")
    claim = coordinator.reserve(op, name)
    if (claim and not claim.source_level and family(name) == "builtin.denoise" and op.source_id
            and coordinator.owns_page(key, op.page_id, copy_scope(runtime, key, op.source_id))):
        claim.owns_copy = True
    if claim and claim.same_page_writer:
        claim.owns_copy = False
    decision = coordinator.decide(op)
    action = decision.action
    if decision.reason in ("task_stopped", "session_closed"):
        return hold(decision.reason, decision.message, action=action)
    if action == ACTION_RENAME and op.auto_name and decision.new_name:
        args["filename"] = Path(decision.new_name).name
        return None
    if action not in (ACTION_ALLOW, ACTION_PAUSE_ASK, ACTION_ASK, ACTION_FORK):
        return hold("unknown_decision")
    may_override = (force and op.effect in (EFFECT_DATA, EFFECT_DISPLAY)
                    and action in (ACTION_PAUSE_ASK, ACTION_FORK))
    if action != ACTION_ALLOW and not may_override:
        forkable = ((action == ACTION_FORK or (claim and action == ACTION_PAUSE_ASK))
                    and can_fork(name, args, op) and not (claim and claim.other_source_writer))
        if not forkable or (probe and not (claim and claim.owns_copy)):
            return hold(decision.reason, decision.message if action != ACTION_FORK else "",
                        action=ACTION_PAUSE_ASK if action == ACTION_FORK else action,
                        next_action=decision.next_action if action != ACTION_FORK else "")
        if not (claim and claim.owns_copy):
            blocked = fork_page(runtime, op, args, decision)
            if blocked is not None:
                return blocked
    if claim and not probe:
        fork = args.get("page_id") if args.get("page_id") != op.page_id else None
        claim.keep(op, fork)
        if reservations is not None:
            reservations.append(claim)
    return None


def fork_page(runtime, op, args, decision):
    """Only page-local handlers can address the copy without taking focus."""
    workspace = runtime.workspace
    call = tool_dispatch.current_call_context()
    if workspace is None or (call and call.caller == "mcp" and not op.source_id):
        return hold(decision.reason)
    if args.get("revision"):
        operations._check_revision(args["revision"], runtime.page_revision(op.page_id))
    if call and cancel_requested(call.cancel_token):
        return failure("cancelled", executed=False)
    before = {str(p.page_id) for p in workspace.list_pages()}
    receipt = workspace.duplicate_page(op.page_id, open_view=False, activate=False, title=None)
    ok = receipt.get("ok") if isinstance(receipt, Mapping) else getattr(receipt, "ok", False)
    new_id = receipt.get("page_id") if isinstance(receipt, Mapping) else getattr(receipt, "page_id", "")
    if not ok or not new_id or new_id == op.page_id or new_id in before:
        return hold(decision.reason)
    copy_page = workspace.get_page(new_id)
    if (copy_page is None or str(copy_page.source_id or "") != op.source_id
            or str(copy_page.page_id) != str(new_id)):
        return hold("isolation_unverified")
    args["page_id"] = new_id
    args.pop("revision", None)  # Original revision was checked before duplicating.
    return None
