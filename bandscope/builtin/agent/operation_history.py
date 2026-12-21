# -*- coding: utf-8 -*-
"""Durable logical operation tracking and duplicate/recovery checks (no Qt).

Tracks write operations on ``TaskRecord.operations`` across interruptions and
process restarts so confirmed side effects are never re-executed, unknown
writes trigger read-only reconciliation before any retry, and request_id
reuse with conflicting parameters is always rejected.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .task_state import TaskRecord

NOT_EXECUTED = "not_executed"
IN_PROGRESS = "in_progress"
APPLIED = "applied"
PARTIAL = "partial"
UNKNOWN = "unknown"

OP_STATES = (NOT_EXECUTED, IN_PROGRESS, APPLIED, PARTIAL, UNKNOWN)

NO_SIDE_EFFECT_CODES = frozenset({
    "declined", "repeated_operation", "request_conflict", "not_authorized",
    "not_executed", "invalid_arguments", "file_exists", "invalid_destination",
    "source_not_found", "stale_target", "revoked", "unsupported_format",
    "unsupported_page_kind", "no_selections", "invalid_selection", "view_limit",
    "protected_page", "image_declined", "invalid_value", "stale_source",
    "intent_persist_failed", "plan_pending", "skipped", "requirements_check_required",
    "decision_required", "confirmation_required", "unknown_tool", "not_found",
    "out_of_scope", "directory_not_selected", "precondition_required", "cancelled_by_user",
})

# Tools whose repeated calls with identical args are legitimate state updates
# (e.g. toggling a view or operating a control to a new step), not idempotent creations.
REPEATABLE_WRITE_TOOLS = frozenset({"operate_control", "manage_view"})

# Volatile metadata keys excluded from logical operation identity.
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


def logical_key(tool: str, args: Mapping[str, Any], *, scope: int = 1) -> str:
    """Logical operation identity independent of request_id."""
    return _sha256_text(f"{int(scope)}:{str(tool or '')}:{args_digest(tool, args)}")[:32]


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


def check_duplicate(
    task: Optional[TaskRecord],
    tool: str,
    args: Mapping[str, Any],
    *,
    scope: Optional[int] = None,
    force_new: bool = False,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Check whether a write call conflicts with, duplicates, or awaits an existing operation.

    Returns ``(action, existing_op)`` where ``action`` is one of:
    - ``"allow"``: safe to register a new intent and execute.
    - ``"conflict"``: same ``request_id`` reused with different arguments.
    - ``"reuse"``: same logical operation already applied/partial; reuse recorded result.
    - ``"unknown"``: same logical operation is in_progress/unknown; reconcile read-only first.
    """
    if task is None or not isinstance(args, Mapping):
        return "allow", None
    ops = ensure_ops_list(task)
    if not ops:
        return "allow", None
    eff_scope = int(scope if scope is not None else ((task.usage or {}).get("scope_version", 1) or 1))
    req_id = str(args.get("request_id") or "").strip()
    digest = args_digest(tool, args)
    lkey = logical_key(tool, args, scope=eff_scope)

    # Rule 1: Same request_id with DIFFERENT arguments is ALWAYS a conflict.
    if req_id:
        for op in reversed(ops):
            if not isinstance(op, Mapping):
                continue
            if str(op.get("request_id") or "").strip() == req_id:
                if str(op.get("tool") or "") != str(tool) or str(op.get("args_digest") or "") != digest:
                    return "conflict", dict(op)
                st = str(op.get("state") or "")
                if st in (APPLIED, PARTIAL):
                    return "reuse", dict(op)
                if st in (UNKNOWN, IN_PROGRESS):
                    return "unknown", dict(op)

    if force_new or tool in REPEATABLE_WRITE_TOOLS:
        return "allow", None

    # Rule 2: Same logical operation with a NEW request_id must still not re-execute.
    for op in reversed(ops):
        if not isinstance(op, Mapping):
            continue
        if str(op.get("logical_key") or "") != lkey:
            continue
        st = str(op.get("state") or "")
        if st in (APPLIED, PARTIAL):
            return "reuse", dict(op)
        if st in (UNKNOWN, IN_PROGRESS):
            return "unknown", dict(op)

    return "allow", None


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
    """Record a write intent BEFORE executing the side effect."""
    if task is None or not isinstance(args, Mapping):
        return None
    eff_scope = int(scope if scope is not None else ((task.usage or {}).get("scope_version", 1) or 1))
    now = time.time()
    entry: Dict[str, Any] = {
        "op_id": op_id or ("op-" + uuid.uuid4().hex[:10]),
        "tool": str(tool),
        "logical_key": logical_key(tool, args, scope=eff_scope),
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


def _compact_receipt(result: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        encoded = json.dumps(dict(result), ensure_ascii=False, allow_nan=False, default=str)
    except Exception:
        return None
    if len(encoded.encode("utf-8")) > 8192:
        return None
    try:
        return json.loads(encoded)
    except Exception:
        return None


def settle_operation(
    task: Optional[TaskRecord],
    op_id: str,
    result: Any,
    *,
    tool: str = "",
    args: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Settle a recorded write intent with its actual observed outcome."""
    if task is None or not op_id:
        return None
    ops = ensure_ops_list(task)
    target = next((o for o in reversed(ops) if isinstance(o, dict) and o.get("op_id") == op_id), None)
    if target is None:
        return None
    now = time.time()
    target["updated_at"] = now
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
    if result.get("ok") is True:
        target["state"] = APPLIED
        target["error_code"] = ""
        target["artifacts"] = extract_artifacts(tool or target.get("tool", ""), args or {}, result)
        summary = result.get("summary") or result.get("message") or ""
        if isinstance(summary, str) and summary.strip():
            target["summary"] = summary.strip()[:240]
        snap = _compact_receipt(result)
        if snap is not None:
            target["receipt"] = snap
        return target
    if has_partial_effect:
        target["state"] = PARTIAL
        target["error_code"] = str(result.get("error_code") or result.get("code") or "partial_effect")[:64]
        target["artifacts"] = extract_artifacts(tool or target.get("tool", ""), args or {}, result)
        summary = result.get("summary") or result.get("message") or ""
        if isinstance(summary, str) and summary.strip():
            target["summary"] = summary.strip()[:240]
        return target
    code = str(result.get("error_code") or result.get("code") or "")
    if code in NO_SIDE_EFFECT_CODES or result.get("executed") is False:
        target["state"] = NOT_EXECUTED
        target["error_code"] = code[:64]
        return target
    target["state"] = UNKNOWN
    target["error_code"] = (code or "write_unknown")[:64]
    return target


def reconcile_operation(
    task: Optional[TaskRecord],
    op_id: str,
    *,
    confirmed: bool,
    artifacts: Sequence[str] = (),
    effects: Optional[Mapping[str, bool]] = None,
    summary: str = "",
) -> Optional[Dict[str, Any]]:
    """Update an unknown/in_progress operation after read-only reconciliation.

    When ``confirmed`` is False, the operation strictly REMAINS ``unknown`` —
    never inferred to be ``not_executed`` from missing cache or timeout.
    """
    if task is None or not op_id:
        return None
    ops = ensure_ops_list(task)
    target = next((o for o in reversed(ops) if isinstance(o, dict) and o.get("op_id") == op_id), None)
    if target is None:
        return None
    target["updated_at"] = time.time()
    if confirmed:
        target["state"] = APPLIED
        target["error_code"] = ""
        if artifacts:
            existing = list(target.get("artifacts") or ())
            for a in artifacts:
                if a and a not in existing:
                    existing.append(str(a)[:200])
            target["artifacts"] = existing[:16]
        if effects:
            merged = dict(target.get("effects") or {})
            merged.update({k: bool(v) for k, v in effects.items()})
            target["effects"] = merged
        if summary:
            target["summary"] = str(summary)[:240]
    else:
        if target.get("state") == IN_PROGRESS:
            target["state"] = UNKNOWN
    return target


def unresolved_operations(task: Optional[TaskRecord]) -> List[Dict[str, Any]]:
    """Return operations whose write outcome is still ``in_progress`` or ``unknown``."""
    if task is None:
        return []
    return [
        dict(op)
        for op in ensure_ops_list(task)
        if isinstance(op, Mapping) and str(op.get("state") or "") in (IN_PROGRESS, UNKNOWN)
    ]


def build_reuse_receipt(op: Mapping[str, Any], *, exact: bool = False) -> Dict[str, Any]:
    """Build a structured receipt reusing a previously confirmed logical operation."""
    snap = op.get("receipt")
    if exact and isinstance(snap, Mapping):
        return dict(snap)
    artifacts = list(op.get("artifacts") or ())
    effects = dict(op.get("effects") or {})
    receipt: Dict[str, Any] = {
        "ok": True,
        "reused": True,
        "op_id": str(op.get("op_id") or ""),
        "tool": str(op.get("tool") or ""),
        "state": str(op.get("state") or APPLIED),
        "artifacts": artifacts,
        "message": str(op.get("summary") or "相同逻辑操作已生效，已复用既有结果，未重复执行。"),
    }
    if effects:
        receipt.update(effects)
    target = op.get("target")
    if isinstance(target, Mapping):
        for key in ("source_id", "page_id", "filename", "project_id", "path"):
            if target.get(key) and key not in receipt:
                receipt[key] = target[key]
    if artifacts and "result_page_id" not in receipt and not any(a.endswith((".csv", ".pdf", ".npz", ".json")) for a in artifacts):
        receipt["result_page_id"] = artifacts[0]
    return receipt


def compact_operations(task: Optional[TaskRecord], *, max_settled: int = 24) -> None:
    """Compact settled operations while strictly preserving all in_progress/unknown/partial records."""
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
    # Strip verbose before_pages snapshots and receipt blobs from already-settled records.
    for o in settled:
        o.pop("before_pages", None)
        o.pop("receipt", None)
    task.operations = protected + settled


__all__ = [
    "APPLIED",
    "IN_PROGRESS",
    "NOT_EXECUTED",
    "NO_SIDE_EFFECT_CODES",
    "OP_STATES",
    "PARTIAL",
    "REPEATABLE_WRITE_TOOLS",
    "UNKNOWN",
    "args_digest",
    "build_reuse_receipt",
    "check_duplicate",
    "compact_operations",
    "ensure_ops_list",
    "extract_artifacts",
    "extract_effects",
    "extract_target",
    "logical_key",
    "reconcile_operation",
    "record_intent",
    "settle_operation",
    "unresolved_operations",
]
