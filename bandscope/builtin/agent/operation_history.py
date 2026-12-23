# -*- coding: utf-8 -*-
"""Factual write operation history for Agent tasks (no Qt).

Records write attempts and their observed outcomes on ``TaskRecord.operations``
for observability, session history, and crash/interruption reporting.

Harness never deduplicates, blocks, or rejects tool calls based on this history:
every call is passed through to the underlying tool, which owns its own
idempotency or baseline checks.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .task_state import TaskRecord

NOT_EXECUTED = "not_executed"
FAILED = "failed"
IN_PROGRESS = "in_progress"
APPLIED = "applied"
PARTIAL = "partial"
UNKNOWN = "unknown"

OP_STATES = (NOT_EXECUTED, FAILED, IN_PROGRESS, APPLIED, PARTIAL, UNKNOWN)

PRE_EXECUTION_ERROR_CODES = frozenset({
    "declined", "repeated_operation", "request_conflict", "not_authorized",
    "not_executed", "invalid_arguments", "file_exists", "invalid_destination",
    "source_not_found", "stale_target", "revoked", "unsupported_format",
    "unsupported_page_kind", "no_selections", "invalid_selection", "view_limit",
    "protected_page", "image_declined", "invalid_value", "stale_source",
    "intent_persist_failed", "plan_pending", "skipped",
    "decision_required", "confirmation_required", "unknown_tool", "not_found",
    "out_of_scope", "directory_not_selected", "precondition_required",
    "cancelled_by_user", "cancelled", "manifest_invalid", "conflict",
    "invalid", "limit", "content_changed", "selftest_required",
    "incomplete_project", "page_not_found", "view_not_found", "busy",
})

_VOLATILE_KEYS = frozenset({"request_id", "call_id", "time", "timestamp"})


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return repr(value)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def args_digest(tool: str, args: Mapping[str, Any]) -> str:
    """Stable digest of tool name + normalized arguments (excluding request_id)."""
    clean = {
        str(k): v
        for k, v in (args or {}).items()
        if str(k) not in _VOLATILE_KEYS
    }
    return _sha256_text(_canonical_json([str(tool or ""), clean]))[:32]


def extract_target(tool: str, args: Mapping[str, Any]) -> Dict[str, str]:
    """Extract normalized target identifiers without storing raw sensitive payloads."""
    out: Dict[str, str] = {}
    if not isinstance(args, Mapping):
        return out
    for key in ("source_id", "page_id", "parent_page_id", "view_id", "project_id", "path", "filename", "result_id"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()[:200]
    return out


def extract_effects(result: Mapping[str, Any]) -> Dict[str, bool]:
    """Extract distinct partial effect flags from a tool receipt (e.g. WorkspaceReceipt)."""
    effects: Dict[str, bool] = {}
    if not isinstance(result, Mapping):
        return effects
    for key in ("page_registered", "view_opened", "focused"):
        if isinstance(result.get(key), bool):
            effects[key] = result[key]
    return effects


def extract_artifacts(tool: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> List[str]:
    """Extract stable artifact references created/modified by a tool call."""
    refs: List[str] = []
    if isinstance(result, Mapping):
        for key in ("result_page_id", "page_id", "result_id", "filename", "project_id", "view_id"):
            val = result.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in refs:
                refs.append(val.strip()[:200])
        for item in (result.get("artifacts") or ()):
            ref = str(item.get("ref") or "") if isinstance(item, Mapping) else str(item or "")
            if ref.strip() and ref.strip() not in refs:
                refs.append(ref.strip()[:200])
    if isinstance(args, Mapping):
        for key in ("filename", "path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in refs:
                refs.append(val.strip()[:200])
    return refs[:16]


def ensure_ops_list(task: Optional[TaskRecord]) -> List[Dict[str, Any]]:
    if task is None:
        return []
    if not isinstance(getattr(task, "operations", None), list):
        task.operations = []
    return task.operations


def record_intent(
    task: Optional[TaskRecord],
    tool: str,
    args: Mapping[str, Any],
    *,
    op_id: str = "",
    scope: Optional[int] = None,
    deliverable_ids: Sequence[str] = (),
    before_pages: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    """Record a factual write attempt BEFORE executing the tool."""
    if task is None or not isinstance(args, Mapping):
        return None
    eff_scope = int(scope if scope is not None else ((task.usage or {}).get("scope_version", 1) or 1))
    now = time.time()
    entry: Dict[str, Any] = {
        "op_id": op_id or ("op-" + uuid.uuid4().hex[:10]),
        "tool": str(tool),
        "args_digest": args_digest(tool, args),
        "request_id": str(args.get("request_id") or "").strip()[:128],
        "scope": eff_scope,
        "target": extract_target(tool, args),
        "deliverable_ids": [str(d) for d in (deliverable_ids or ()) if d][:8],
        "state": IN_PROGRESS,
        "effects": {},
        "artifacts": [],
        "error_code": "",
        "summary": "",
        "created_at": now,
        "updated_at": now,
    }
    if before_pages:
        entry["before_pages"] = [str(p) for p in list(before_pages)[:256]]
    ops = ensure_ops_list(task)
    ops.append(entry)
    compact_operations(task)
    return entry


def settle_operation(
    task: Optional[TaskRecord],
    op_id: str,
    result: Any,
    *,
    tool: str = "",
    args: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Settle a recorded write attempt into applied / partial / not_executed / failed / unknown."""
    if task is None or not op_id:
        return None
    ops = ensure_ops_list(task)
    target = next((o for o in reversed(ops) if isinstance(o, dict) and o.get("op_id") == op_id), None)
    if target is None:
        return None
    target["updated_at"] = time.time()
    if not isinstance(result, Mapping):
        target["state"] = UNKNOWN
        target["error_code"] = "missing_receipt"
        return target
    effects = extract_effects(result)
    if effects:
        target["effects"] = effects
    has_partial_effect = bool(
        result.get("page_registered") is True
        or result.get("view_opened") is True
        or result.get("focused") is True
        or result.get("partial") is True
    )
    summary = result.get("summary") or result.get("message") or ""
    if isinstance(summary, str) and summary.strip():
        target["summary"] = summary.strip()[:240]
    if result.get("ok") is True:
        target["state"] = APPLIED
        target["error_code"] = ""
        target["artifacts"] = extract_artifacts(tool or target.get("tool", ""), args or {}, result)
        return target
    if has_partial_effect:
        target["state"] = PARTIAL
        target["error_code"] = str(result.get("error_code") or result.get("code") or "partial_effect")[:64]
        target["artifacts"] = extract_artifacts(tool or target.get("tool", ""), args or {}, result)
        return target
    code = str(result.get("error_code") or result.get("code") or "")
    if code == "write_unknown":
        target["state"] = UNKNOWN
        target["error_code"] = "write_unknown"
        return target
    if result.get("executed") is False or code in PRE_EXECUTION_ERROR_CODES:
        target["state"] = NOT_EXECUTED
        target["error_code"] = code[:64]
        return target
    target["state"] = FAILED
    target["error_code"] = (code or "action_failed")[:64]
    return target


def unresolved_operations(task: Optional[TaskRecord]) -> List[Dict[str, Any]]:
    """Return write records whose outcome is ``in_progress`` or ``unknown`` (informational only)."""
    if task is None:
        return []
    return [
        dict(op)
        for op in ensure_ops_list(task)
        if isinstance(op, Mapping) and str(op.get("state") or "") in (IN_PROGRESS, UNKNOWN)
    ]


def compact_operations(task: Optional[TaskRecord], *, max_settled: int = 24) -> None:
    """Compact older settled operation records while preserving recent and unresolved entries."""
    if task is None:
        return
    ops = ensure_ops_list(task)
    if len(ops) <= max_settled:
        return
    protected = [
        o for o in ops
        if isinstance(o, dict) and str(o.get("state") or "") in (IN_PROGRESS, UNKNOWN, PARTIAL)
    ]
    settled = [
        o for o in ops
        if isinstance(o, dict) and str(o.get("state") or "") not in (IN_PROGRESS, UNKNOWN, PARTIAL)
    ]
    if len(settled) > max_settled:
        settled = settled[-max_settled:]
    for o in settled:
        o.pop("before_pages", None)
        o.pop("receipt", None)
    task.operations = protected + settled


__all__ = [
    "APPLIED",
    "FAILED",
    "IN_PROGRESS",
    "NOT_EXECUTED",
    "OP_STATES",
    "PARTIAL",
    "PRE_EXECUTION_ERROR_CODES",
    "UNKNOWN",
    "args_digest",
    "compact_operations",
    "ensure_ops_list",
    "extract_artifacts",
    "extract_effects",
    "extract_target",
    "record_intent",
    "settle_operation",
    "unresolved_operations",
]
