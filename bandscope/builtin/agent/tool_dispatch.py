# -*- coding: utf-8 -*-
"""Explicit per-call context and tool dispatch preflight (no Qt).

Separates tool lookup, caller/boundary checks, ``run_plugin_action`` resolution,
authorization, interaction/UI-confirmation routing, and conflict gating from
``AgentRuntime``.  Also provides a ``contextvars``-backed :class:`CallContext`
so concurrent read workers never mutate shared instance fields on
``AgentRuntime`` (such as ``_current_caller_id`` or ``_suppress_tool_record``).
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

from bandscope.contracts.agent import AuthorizationClass, AuthorizationDecision
from bandscope.contracts.errors import ErrorCode

from .tools import Rejected, failure

BUILTIN_PROJECT_GATE_TOOLS = frozenset({"load_project", "reload_project"})
MCP_FORBIDDEN_PROJECT_TOOLS = frozenset({"search_project_files", "edit_project_file"})


@dataclass(frozen=True)
class CallContext:
    """Immutable identity and recording contract for a single tool invocation."""

    session_id: str = ""
    task_id: str = ""
    caller: str = "agent"
    caller_id: str = "agent"
    call_id: str = ""
    record_call: bool = True
    conflict_override: bool = False
    cancel_token: Any = None
    search_deadline: Optional[float] = None
    mcp_grant: Any = None
    mcp_request_id: Optional[str] = None
    export_generation: Optional[int] = None


_CURRENT_CONTEXT: contextvars.ContextVar[Optional[CallContext]] = contextvars.ContextVar(
    "bandscope_agent_call_context",
    default=None,
)


def current_call_context() -> Optional[CallContext]:
    return _CURRENT_CONTEXT.get()


@contextlib.contextmanager
def call_context_scope(ctx: CallContext) -> Iterator[CallContext]:
    token = _CURRENT_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT_CONTEXT.reset(token)


def effective_caller_id(runtime: Any = None, fallback: str = "agent") -> str:
    """Return the active invocation's caller_id without relying on mutable instance state."""
    ctx = _CURRENT_CONTEXT.get()
    if ctx is not None and ctx.caller_id:
        return ctx.caller_id
    if runtime is not None:
        return str(getattr(runtime, "_current_caller_id", fallback) or fallback)
    return str(fallback or "agent")


@dataclass
class DispatchPlan:
    """Outcome of dispatch validation, authorization, and conflict gating."""

    status: str  # "execute" | "failed" | "interaction" | "ui_confirm_required" | "conflict"
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    entry: Optional[Mapping[str, Any]] = None
    contribution: Any = None
    spec: Any = None
    op_class: AuthorizationClass = AuthorizationClass.READ
    plugin_request: Optional[str] = None
    receipt: Optional[Dict[str, Any]] = None
    confirm_prompt: Optional[Dict[str, Any]] = None
    requires_ui_confirm: bool = False


def resolve_catalog_entry(
    catalog: Mapping[str, Mapping[str, Any]],
    name: str,
    args: Mapping[str, Any],
    *,
    caller: str = "agent",
) -> DispatchPlan:
    """Lookup tool, enforce MCP restrictions, validate schema, and resolve plugin actions."""
    call_name = str(name or "")
    call_args = dict(args) if isinstance(args, Mapping) else {}
    entry = catalog.get(call_name)
    if entry is None:
        return DispatchPlan(
            status="failed",
            name=call_name,
            args=call_args,
            receipt={"ok": False, "error_code": "unknown_tool", "message": f"未知工具：{call_name}"},
        )
    spec = entry["tool"]
    contribution = entry.get("contribution")
    op_class: AuthorizationClass = entry.get("op_class") or AuthorizationClass.READ

    if caller == "mcp" and call_name in MCP_FORBIDDEN_PROJECT_TOOLS:
        return DispatchPlan(
            status="failed",
            name=call_name,
            args=call_args,
            entry=entry,
            spec=spec,
            op_class=op_class,
            receipt=failure(
                "not_authorized",
                reason="caller_not_allowed",
                executed=False,
                message="外部 MCP 不提供此工程搜索或编辑工具。",
            ),
        )
    if caller == "mcp" and call_name == "read_project_file" and ("start_line" in call_args or "end_line" in call_args):
        return DispatchPlan(
            status="failed",
            name=call_name,
            args=call_args,
            entry=entry,
            spec=spec,
            op_class=op_class,
            receipt=failure(
                "invalid_arguments",
                reason="unexpected_field",
                field="arguments",
                executed=False,
                message="外部 MCP 的读取接口仅接受原参数 project_id 和 path。",
            ),
        )
    try:
        spec.validate(call_args)
    except Rejected as exc:
        return DispatchPlan(
            status="failed",
            name=call_name,
            args=call_args,
            entry=entry,
            spec=spec,
            op_class=op_class,
            receipt=exc.receipt(),
        )

    plugin_request = None
    if call_name == "run_plugin_action" and contribution is None:
        # Resolve once, then authorize the actual contribution, including its source.
        call_name = call_args["tool_id"]
        plugin_request = call_args["request_id"]
        call_args = dict(call_args.get("params") or {})
        entry = catalog.get(call_name)
        if not entry or not entry.get("contribution"):
            return DispatchPlan(
                status="failed",
                name=call_name,
                args=call_args,
                plugin_request=plugin_request,
                receipt=failure("not_found", message="插件动作不存在或已停用。"),
            )
        contribution = entry["contribution"]
        spec = entry["tool"]
        op_class = entry["op_class"]
        try:
            spec.validate(call_args)
        except Rejected as exc:
            return DispatchPlan(
                status="failed",
                name=call_name,
                args=call_args,
                entry=entry,
                contribution=contribution,
                spec=spec,
                op_class=op_class,
                plugin_request=plugin_request,
                receipt=exc.receipt(),
            )

    return DispatchPlan(
        status="execute",
        name=call_name,
        args=call_args,
        entry=entry,
        contribution=contribution,
        spec=spec,
        op_class=op_class,
        plugin_request=plugin_request,
    )


def evaluate_authorization(
    plan: DispatchPlan,
    *,
    auth_decide: Callable[[AuthorizationClass], Any],
    auth_level_value: Callable[[], str],
) -> DispatchPlan:
    """Apply authorization policy without invoking UI confirmation callbacks."""
    entry = plan.entry or {}
    spec = plan.spec
    op_class = plan.op_class
    contribution = plan.contribution

    if getattr(spec, "interaction", False) or op_class is AuthorizationClass.CHOICE:
        plan.status = "interaction"
        return plan

    if op_class in (AuthorizationClass.INSTALL, AuthorizationClass.REPLACE_CORE_PROVIDER):
        plan.status = "ui_confirm_required"
        plan.requires_ui_confirm = True
        plan.receipt = {
            "ok": False,
            "error_code": ErrorCode.CONFIRMATION_REQUIRED.value,
            "requires_ui_confirm": True,
            "message": "安装插件或在设置中切换核心服务提供者只能由用户在界面上显式确认，模型不能执行。",
        }
        return plan

    builtin_project_gate = (
        contribution is None
        and entry.get("source") == "builtin"
        and plan.name in BUILTIN_PROJECT_GATE_TOOLS
    )
    if builtin_project_gate:
        plan.status = "execute"
        return plan

    decision = auth_decide(op_class)
    if decision.allowed:
        plan.status = "execute"
        return plan

    requires_ui_confirm = (
        decision.decision is AuthorizationDecision.ASK
        and not decision.selftest_required
    )
    plan.status = "ui_confirm_required"
    plan.requires_ui_confirm = requires_ui_confirm
    plan.confirm_prompt = {
        "kind": "tool_confirm",
        "op_class": getattr(op_class, "value", str(op_class)),
        "tool": plan.name,
        "level": auth_level_value(),
        "decision": decision.to_dict(),
        "message": decision.message,
    }
    plan.receipt = {
        "ok": False,
        "error_code": decision.code,
        "message": decision.message,
        "decision": decision.to_dict(),
        "requires_ui_confirm": requires_ui_confirm,
    }
    return plan


def preflight_read_only(
    catalog: Mapping[str, Mapping[str, Any]],
    name: str,
    args: Mapping[str, Any],
    *,
    caller: str = "agent",
    check_boundary: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    check_sources: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    auth_decide: Optional[Callable[[AuthorizationClass], Any]] = None,
    auth_level_value: Optional[Callable[[], str]] = None,
    conflict_check: Optional[Callable[[str, Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
) -> DispatchPlan:
    """Side-effect-free preflight used to decide batch parallelism eligibility.

    Never consumes confirmations, creates interactions, acquires write locks,
    or records session entries.
    """
    plan = resolve_catalog_entry(catalog, name, args, caller=caller)
    if plan.status != "execute":
        return plan
    try:
        if callable(check_boundary):
            check_boundary(plan.name, plan.args)
        if callable(check_sources):
            check_sources(plan.name, plan.args)
    except Rejected as exc:
        plan.status = "failed"
        plan.receipt = exc.receipt()
        return plan
    if callable(auth_decide) and callable(auth_level_value):
        plan = evaluate_authorization(plan, auth_decide=auth_decide, auth_level_value=auth_level_value)
        if plan.status != "execute":
            return plan
    if callable(conflict_check):
        conflict = conflict_check(plan.name, plan.args)
        if conflict is not None:
            plan.status = "conflict"
            plan.receipt = dict(conflict)
    return plan


def validate_crop_contribution_args(
    name: str,
    call_args: Dict[str, Any],
    *,
    live_page_state: Callable[[str], Mapping[str, Any]],
    target_page_id: Callable[[Mapping[str, Any]], Any],
    check_revision: Callable[[Any, Any], None],
) -> Optional[Dict[str, Any]]:
    """Validate crop selection contribution preconditions before invoking."""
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
    elif name == "builtin.crop_selection:commit_draft_selections":
        if not all(call_args.get(k) for k in ("revision", "view_id", "page_id")):
            return failure("invalid_arguments", message="提交临时选区需要 view_id、page_id、revision。", executed=False)
    if name in ("builtin.crop_selection:add_selection", "builtin.crop_selection:commit_draft_selections"):
        if call_args.get("revision"):
            page_id = str(call_args.get("page_id") or target_page_id(call_args) or "")
            state = live_page_state(page_id)
            check_revision(call_args["revision"], state["revision"])
            call_args["expected_revision"] = state["selection_revision"]
    return None


__all__ = [
    "BUILTIN_PROJECT_GATE_TOOLS",
    "CallContext",
    "DispatchPlan",
    "MCP_FORBIDDEN_PROJECT_TOOLS",
    "call_context_scope",
    "current_call_context",
    "effective_caller_id",
    "evaluate_authorization",
    "preflight_read_only",
    "resolve_catalog_entry",
    "validate_crop_contribution_args",
]
