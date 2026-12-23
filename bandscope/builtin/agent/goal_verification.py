# -*- coding: utf-8 -*-
"""Goal progress recording and artifact summary helpers (no Qt).

Records model-reported goal criteria updates and collects tool receipt facts
and artifact references for ``GoalCard`` display.  The host never downgrades,
rejects, or blocks goal completion based on automated evidence matching.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .sessions import jsonable
from .task_state import (
    BLOCKED_CRITERION,
    FAILED,
    PASSED,
    PENDING,
    Criterion,
    TaskRecord,
)

NO_RECORD_ERROR_CODES = frozenset({
    "not_executed", "repeated_operation", "declined", "image_declined",
    "revoked", "cancelled", "request_conflict",
})


def _safe_json(value: Any) -> Any:
    try:
        return jsonable(value)
    except Exception:
        return str(value)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_value(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return repr(value)


def current_evidence(task: Optional[TaskRecord], scope: Optional[int] = None) -> List[Dict[str, Any]]:
    if task is None:
        return []
    if scope is None:
        try:
            scope = int((task.usage or {}).get("scope_version", 1) or 1)
        except Exception:
            scope = 1
    return [
        item for item in task.evidence
        if isinstance(item, dict) and int(item.get("scope", 0) or 0) == scope
    ]


def evidence_ref_id(item: Mapping[str, Any]) -> str:
    """Stable reference ID for one recorded tool receipt."""
    existing = item.get("ev_id")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()[:32]
    basis = {
        k: item.get(k)
        for k in ("scope", "tool", "refs", "facts", "digest", "partial")
        if item.get(k) is not None
    }
    return "ev-" + hashlib.sha256(digest_value(basis).encode("utf-8", errors="replace")).hexdigest()[:10]


def add_evidence(task: Optional[TaskRecord], item: Dict[str, Any]) -> bool:
    if task is None or not isinstance(item, dict):
        return False
    safe = _safe_json(item)
    if not safe.get("ev_id"):
        safe["ev_id"] = evidence_ref_id(safe)
    signature = digest_value({k: v for k, v in safe.items() if k not in ("time", "call_id", "request_id", "ev_id")})
    for existing in task.evidence:
        if not isinstance(existing, dict):
            continue
        if digest_value({k: v for k, v in existing.items() if k not in ("time", "call_id", "request_id", "ev_id")}) == signature:
            if not existing.get("ev_id"):
                existing["ev_id"] = safe["ev_id"]
            return False
    task.evidence.append(safe)
    if len(task.evidence) > 96:
        del task.evidence[:-96]
    return True


def record_error(task: Optional[TaskRecord], tool: str, details: Mapping[str, Any]) -> bool:
    if task is None or not isinstance(details, Mapping):
        return False
    err = dict(details)
    err.setdefault("tool", str(tool or ""))
    err.setdefault("scope", int((task.usage or {}).get("scope_version", 1) or 1))
    err = _safe_json(err)
    signature = digest_value({k: v for k, v in err.items() if k not in ("time", "call_id", "request_id", "updated")})
    for existing in task.errors:
        if not isinstance(existing, dict):
            continue
        if digest_value({k: v for k, v in existing.items() if k not in ("time", "call_id", "request_id", "updated")}) == signature:
            return False
    task.errors.append(err)
    if len(task.errors) > 48:
        del task.errors[:-48]
    if isinstance(task.usage, dict):
        task.usage["corrections"] = int(task.usage.get("corrections", 0) or 0) + 1
    return True


def receipt_facts(raw: Any) -> Dict[str, Any]:
    facts: Dict[str, Any] = {}
    if not isinstance(raw, Mapping):
        return facts
    for key in (
        "result_page_id", "page_id", "result_id", "review_id", "image_id", "filename", "kind",
        "fmt", "verified", "view_count", "curve_count", "zoomed", "status",
        "verification_status", "version", "digest", "content_digest", "installed_version",
        "page_registered", "view_opened", "focused", "executed", "partial", "source_id",
        "view_id",
    ):
        value = raw.get(key)
        if isinstance(value, (str, int, float, bool)):
            if isinstance(value, str) and len(value) > 300:
                continue
            facts[key] = value
    review = raw.get("review")
    if isinstance(review, Mapping):
        for key in ("review_id", "status", "visual_status", "delta_mean", "signal_mean", "control_mean"):
            value = review.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                facts["review_" + key] = round(value, 6) if isinstance(value, float) else value
            elif isinstance(value, str) and len(value) <= 120:
                facts["review_" + key] = value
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
        facts["shape"] = [
            int(x) for x in shape[:8]
            if isinstance(x, (int, float)) and not isinstance(x, bool)
        ]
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


def receipt_refs(raw: Any, args: Any) -> List[str]:
    refs: List[str] = []
    args = args if isinstance(args, Mapping) else {}
    if isinstance(raw, Mapping):
        for key in ("result_page_id", "page_id", "result_id", "review_id", "image_id", "filename", "project_id"):
            value = raw.get(key)
            if isinstance(value, str) and value and value not in refs:
                refs.append(value)
        review = raw.get("review")
        if isinstance(review, Mapping):
            rev_id = review.get("review_id")
            if isinstance(rev_id, str) and rev_id and rev_id not in refs:
                refs.append(rev_id)
        for item in raw.get("artifacts") or ():
            ref = str(item.get("ref") or "") if isinstance(item, Mapping) else str(item or "")
            if ref and ref not in refs:
                refs.append(ref)
    value = args.get("project_id")
    if isinstance(value, str) and value and value not in refs:
        refs.append(value)
    return refs[:32]


def goal_artifacts(task: Optional[TaskRecord], project_id: str = "") -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    seen = set()
    if task is None:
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

    for ev in task.evidence:
        if not isinstance(ev, Mapping):
            continue
        if ev.get("kind") == "file" and ev.get("ref"):
            add("file", ev.get("ref"), ev.get("ref"))
        for ref in ev.get("refs") or ():
            if not isinstance(ref, str) or not ref:
                continue
            if any(ref.lower().endswith(ext) for ext in (".csv", ".pdf", ".npz")):
                add("file", ref, ref)
            elif ref.startswith("plugin:") or ref == project_id:
                add("plugin", ref, ref)
            else:
                add("result", ref, ref)
    if project_id:
        add("plugin", project_id, project_id)
    return items[:16]


def apply_update_goal(
    existing_criteria: Sequence[Criterion],
    args: Mapping[str, Any],
    *,
    scope_version: int = 1,
) -> Dict[str, Any]:
    """Record model-reported goal progress without host evidence rejection or downgrade."""
    old = [item for item in existing_criteria if isinstance(item, Criterion)]
    old_by_id = {item.id: item for item in old}
    has_updates_field = isinstance(args.get("updates"), list) and bool(args.get("updates"))
    raw_specs = args.get("updates") if has_updates_field else (args.get("criteria") or ())
    specs = [item for item in raw_specs if isinstance(item, Mapping)]
    incremental = bool(
        has_updates_field
        or args.get("incremental") is True
        or not specs
        or any(str(s.get("id") or "").strip() in old_by_id and not str(s.get("text") or "").strip() for s in specs)
    )

    new_by_id: Dict[str, Criterion] = {
        c.id: Criterion(c.id, c.text, c.state, c.evidence, list(c.deliverable_ids), str(c.kind or ""))
        for c in old
    } if incremental else {}
    order_ids: List[str] = [c.id for c in old] if incremental else []

    for spec in specs:
        cid = str(spec.get("id") or "").strip()[:64]
        if not cid:
            continue
        existing = old_by_id.get(cid)
        text = str(spec.get("text") or "").strip() or (existing.text if existing is not None else cid)
        state = str(spec.get("state") or (existing.state if existing is not None else PENDING))
        if state not in (PENDING, PASSED, FAILED, BLOCKED_CRITERION):
            state = PENDING
        evidence = str(spec.get("evidence") or "").strip()
        raw_ev_refs = spec.get("evidence_refs")
        ev_refs = (
            [str(r).strip()[:200] for r in raw_ev_refs[:16] if isinstance(r, str) and r.strip()]
            if isinstance(raw_ev_refs, (list, tuple))
            else []
        )
        if not evidence and ev_refs:
            evidence = "；".join(ev_refs)
        elif not evidence and existing is not None and state == existing.state:
            evidence = existing.evidence
        note = str(spec.get("note") or "").strip()
        if note and not evidence:
            evidence = note
        raw_dids = spec.get("deliverable_ids")
        dids = (
            [str(x).strip()[:64] for x in raw_dids[:16] if isinstance(x, str) and x.strip()]
            if isinstance(raw_dids, (list, tuple))
            else (list(existing.deliverable_ids) if existing is not None else [])
        )
        ckind = str(spec.get("kind") or (existing.kind if existing is not None else "") or "").strip()[:64]
        crit = Criterion(cid, text, state, evidence, dids, ckind)
        if cid not in new_by_id:
            order_ids.append(cid)
        new_by_id[cid] = crit

    new_criteria: List[Criterion] = [new_by_id[cid] for cid in order_ids if cid in new_by_id]
    status = str(args.get("status") or "continue")
    if status not in ("continue", "complete", "blocked"):
        status = "continue"
    reason = str(args.get("reason") or "").strip()
    passed_count = sum(1 for item in new_criteria if item.state == PASSED)
    receipt: Dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "status": status,
        "scope_version": int(scope_version or 1),
        "criteria": [item.to_dict() for item in new_criteria],
        "reason": reason,
        "summary": (
            f"已更新目标进度：{status}（已标记通过 {passed_count}/{len(new_criteria)}）"
            if new_criteria
            else f"已更新目标进度：{status}"
        ),
    }
    return {
        "ok": True,
        "criteria": new_criteria,
        "status": status,
        "reason": reason,
        "receipt": receipt,
    }


__all__ = [
    "NO_RECORD_ERROR_CODES",
    "add_evidence",
    "apply_update_goal",
    "current_evidence",
    "digest_value",
    "evidence_ref_id",
    "goal_artifacts",
    "receipt_facts",
    "receipt_refs",
    "record_error",
    "sha256_file",
]
