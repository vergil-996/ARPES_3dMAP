# -*- coding: utf-8 -*-
"""Goal evidence extraction and outcome verification (no Qt).

Extracts verifiable facts and references from attributed tool receipts, checks
live workspace artifacts and unresolved review disputes, and decides criterion
acceptance or downgrade for both normal replies and goal mode.

``task_state.py`` continues to own ``TaskRecord`` and state transitions.
The controller persists evidence, updates goal cards, and emits notices.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .sessions import jsonable
from .task_state import (
    BLOCKED_CRITERION,
    PASSED,
    PENDING,
    Criterion,
    TaskRecord,
)
from .tools import failure

FORBIDDEN_EVIDENCE = frozenset({
    "已完成", "完成", "done", "completed", "complete", "请求已发出", "请求已发送",
    "requestsent", "后台任务已启动", "后台已启动", "backgroundtaskstarted",
    "backgroundstarted", "代码已写完", "codewritten", "已启动", "started",
    "已写好", "written", "已发送", "sent",
})

NO_RECORD_ERROR_CODES = frozenset({
    "not_executed", "repeated_operation", "declined", "image_declined",
    "revoked", "cancelled", "request_conflict",
})

_RESULT_ID_RE = re.compile(r"\bres-[0-9a-f]{6,16}\b", re.I)
_REVIEW_ID_RE = re.compile(r"\brev-[0-9a-f]{6,16}\b", re.I)
_REF_TOKEN_RE = re.compile(r"[0-9a-f]{12,}|[\w\-]+\.(?:csv|pdf|npz|json)|plugin:[a-z0-9_:-]+", re.I)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}")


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


def add_evidence(task: Optional[TaskRecord], item: Dict[str, Any]) -> bool:
    if task is None or not isinstance(item, dict):
        return False
    safe = _safe_json(item)
    signature = digest_value({k: v for k, v in safe.items() if k not in ("time", "call_id", "request_id")})
    for existing in task.evidence:
        if not isinstance(existing, dict):
            continue
        if digest_value({k: v for k, v in existing.items() if k not in ("time", "call_id", "request_id")}) == signature:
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


def evidence_supported(
    evidence: Any,
    items: Sequence[Mapping[str, Any]],
    *,
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> bool:
    """Return True only when a criterion evidence string is backed by attributed receipts."""
    text = str(evidence or "").strip()
    if not text:
        return False
    normalized = re.sub(r"[\s，。,.；;：:！!、\-–—()（）\[\]【】\"'“”‘’]+", "", text).lower()
    if normalized in FORBIDDEN_EVIDENCE:
        return False
    pieces = [p for p in re.split(r"[，。,.；;、\s]+", text) if p.strip()]
    if pieces and all(re.sub(r"\s+", "", p).lower() in FORBIDDEN_EVIDENCE for p in pieces):
        return False
    facts_corpus: List[Any] = []
    refs_all: List[str] = []
    summaries: List[str] = []
    numbers = set()

    def collect(value: Any) -> None:
        if isinstance(value, Mapping):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)
        elif isinstance(value, bool):
            return
        elif isinstance(value, (int, float)):
            numbers.add(str(value))
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped:
                for number in _NUMBER_RE.findall(stripped):
                    numbers.add(number)

    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        facts = item.get("facts")
        if isinstance(facts, Mapping):
            facts_corpus.append(facts)
            collect(facts)
        refs = item.get("refs")
        if isinstance(refs, (list, tuple)):
            for ref in refs:
                refs_all.append(str(ref))
        if item.get("ref"):
            refs_all.append(str(item.get("ref")))
        if item.get("digest"):
            facts_corpus.append({"digest": item.get("digest")})
            collect(item.get("digest"))
        if item.get("summary"):
            summaries.append(str(item.get("summary")))

    cited_results = _RESULT_ID_RE.findall(text)
    cited_reviews = _REVIEW_ID_RE.findall(text)
    if cited_results or cited_reviews:
        m_store = measure_store or {}
        r_store = review_store or {}
        c_store = conflicts or {}
        my_sid = str(session_id or "")
        for rid in cited_results:
            rec = m_store.get(rid)
            if rec is None or (rec.get("session_id") and str(rec.get("session_id")) != my_sid):
                return False
            if (my_sid, rid) in c_store:
                return False
        for rev_id in cited_reviews:
            rev = r_store.get(rev_id)
            if rev is None or (rev.get("session_id") and str(rev.get("session_id")) != my_sid):
                return False
            if rev.get("status") != "supports":
                return False
        if callable(page_revision):
            for rid in cited_results:
                rec = m_store.get(rid) or {}
                pid = str(rec.get("page_id") or "")
                if pid:
                    try:
                        live_rev = page_revision(pid)
                        if live_rev and str(rec.get("revision") or "") != str(live_rev):
                            return False
                    except Exception:
                        pass
            for rev_id in cited_reviews:
                rev = r_store.get(rev_id) or {}
                pid = str(rev.get("page_id") or "")
                if pid:
                    try:
                        live_rev = page_revision(pid)
                        if live_rev and str(rev.get("revision") or "") != str(live_rev):
                            return False
                    except Exception:
                        pass

    if not facts_corpus and not refs_all and not summaries:
        return True
    corpus = {"facts": facts_corpus, "refs": refs_all, "summaries": summaries}
    corpus_text = json.dumps(corpus, ensure_ascii=False, sort_keys=True, default=str).lower()
    ref_tokens = _REF_TOKEN_RE.findall(text)
    if ref_tokens:
        known = [ref.lower() for ref in refs_all]
        matched = [
            (tok.lower() in corpus_text or any(tok.lower() in k or k in tok.lower() for k in known))
            for tok in ref_tokens
        ]
        if any(matched) and all(matched):
            return True
        if not any(matched):
            return False
    claim_numbers = _NUMBER_RE.findall(text)
    if claim_numbers:
        for number in claim_numbers:
            if number in numbers or any(number in known for known in numbers):
                return True
        return False
    for word in _WORD_RE.findall(text):
        if word.lower() in corpus_text:
            return True
    return False


def verify_turn_outcomes(
    entries: Sequence[Mapping[str, Any]],
    *,
    turn_id: Optional[int] = None,
    session_id: str = "",
    get_page: Optional[Callable[[str], Any]] = None,
    live_page_state: Optional[Callable[[str], Mapping[str, Any]]] = None,
    unresolved_conflicts_for: Optional[Callable[[str, Sequence[str]], Sequence[Mapping[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Verify artifacts written during the current turn against live workspace state."""
    checked: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []
    disputes: List[Dict[str, Any]] = []
    turn_result_ids: set = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("kind") != "tool":
            continue
        if turn_id is not None and entry.get("turn") not in (turn_id, None):
            continue
        result = entry.get("result")
        if not isinstance(result, Mapping) or not result.get("ok"):
            continue
        inner = result.get("result") if isinstance(result.get("result"), Mapping) else result
        rid = inner.get("result_id")
        if isinstance(rid, str) and rid:
            turn_result_ids.add(rid)
        created_pid = inner.get("result_page_id") or (
            inner.get("page_id") if entry.get("name") in ("create_result", "commit_result") else None
        )
        if created_pid and callable(get_page):
            exists = get_page(str(created_pid)) is not None
            checked.append({"kind": "page", "page_id": str(created_pid), "exists": exists})
            if not exists:
                mismatches.append({"kind": "page_missing", "page_id": str(created_pid), "tool": entry.get("name")})
        sel_ids = inner.get("selection_ids")
        if sel_ids is None and inner.get("selection_id") is not None:
            sel_ids = [inner.get("selection_id")]
        sel_pid = inner.get("page_id")
        if sel_ids and sel_pid and callable(live_page_state):
            live = live_page_state(str(sel_pid))
            live_ids = set(str(x) for x in (live.get("selection_ids") or ()))
            missing_ids = [str(sid) for sid in sel_ids if str(sid) not in live_ids]
            checked.append({
                "kind": "selections",
                "page_id": str(sel_pid),
                "expected": [str(s) for s in sel_ids],
                "missing": missing_ids,
            })
            if missing_ids:
                mismatches.append({
                    "kind": "selection_missing",
                    "page_id": str(sel_pid),
                    "missing_ids": missing_ids,
                    "tool": entry.get("name"),
                })
    if turn_result_ids and callable(unresolved_conflicts_for):
        for conflict in unresolved_conflicts_for(session_id, sorted(turn_result_ids)):
            disputes.append(dict(conflict))
    return {
        "verified": (not mismatches) and (not disputes),
        "checked": checked,
        "mismatches": mismatches,
        "disputes": disputes,
    }


def format_dispute_notice(disputes: Sequence[Mapping[str, Any]]) -> str:
    parts: List[str] = []
    for item in list(disputes)[:4]:
        rid = item.get("result_id", "")
        rev_id = item.get("review_id", "")
        delta = item.get("delta_mean")
        sig_m = item.get("signal_mean")
        ctrl_m = item.get("control_mean")
        st = item.get("status", "inconclusive")
        detail = f"{rid}（{rev_id}，{st}"
        if sig_m is not None and ctrl_m is not None and delta is not None:
            detail += f"，候选均值 {sig_m:.4g} / 对照均值 {ctrl_m:.4g} / 差值 {delta:+.4g}"
        detail += "）"
        parts.append(detail)
    return "存在未解决的候选复核分歧：" + "；".join(parts) + "。请核实后再下物理结论。"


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


def evaluate_update_goal(
    existing_criteria: Sequence[Criterion],
    args: Mapping[str, Any],
    current_items: Sequence[Mapping[str, Any]],
    *,
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Validate an ``update_goal`` tool call without mutating controller state."""
    old = [item for item in existing_criteria if isinstance(item, Criterion)]
    specs = [item for item in (args.get("criteria") or ()) if isinstance(item, Mapping)]
    spec_by_id = {str(item.get("id")): item for item in specs}
    narrowing: List[str] = []
    for criterion in old:
        spec = spec_by_id.get(criterion.id)
        if spec is None or str(spec.get("text") or "").strip() != criterion.text:
            narrowing.append(criterion.id)
    if narrowing:
        return {
            "ok": False,
            "error_code": "criteria_narrowed",
            "narrowing": narrowing,
            "receipt": failure(
                "criteria_narrowed",
                executed=False,
                criteria_ids=narrowing,
                next_action="不得删除或改写原有验收条件；未经用户同意不得缩减范围。",
            ),
        }
    new_criteria: List[Criterion] = []
    rejected: List[Dict[str, Any]] = []
    for spec in specs:
        cid = str(spec.get("id") or "").strip()
        text = str(spec.get("text") or "").strip()
        if not cid or not text:
            continue
        state = str(spec.get("state") or PENDING)
        if state not in (PENDING, PASSED, "failed", BLOCKED_CRITERION):
            state = PENDING
        evidence = str(spec.get("evidence") or "").strip()
        if state == PASSED and not evidence_supported(
            evidence,
            current_items,
            session_id=session_id,
            measure_store=measure_store,
            review_store=review_store,
            conflicts=conflicts,
            page_revision=page_revision,
        ):
            rejected.append({"id": cid, "reason": "unsupported_evidence" if evidence else "missing_evidence"})
            state = PENDING
            evidence = ""
        new_criteria.append(Criterion(cid, text, state, evidence))
    status = str(args.get("status") or "continue")
    reason = str(args.get("reason") or "").strip()
    all_passed = bool(new_criteria) and all(item.state == PASSED for item in new_criteria)
    blocked_any = any(item.state == BLOCKED_CRITERION for item in new_criteria)
    host_status = status
    if status == "complete" and not all_passed:
        host_status = "continue"
    if status == "blocked" or (blocked_any and status != "complete"):
        host_status = "blocked"
    receipt: Dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "status": host_status,
        "requested_status": status,
        "criteria": [item.to_dict() for item in new_criteria],
        "rejected": rejected,
        "reason": reason,
    }
    if rejected:
        receipt["host_note"] = "部分条件因依据不足保留为 pending；请补充可核验回执，不能把文字总结当作通过。"
        receipt["summary"] = "部分验收条件缺少可核验依据"
    else:
        receipt["summary"] = "已记录目标条件：通过 %d/%d" % (
            sum(1 for item in new_criteria if item.state == PASSED),
            len(new_criteria),
        )
    return {
        "ok": True,
        "criteria": new_criteria,
        "rejected": rejected,
        "host_status": host_status,
        "all_passed": all_passed,
        "reason": reason,
        "receipt": receipt,
    }


def evaluate_goal_reply_criteria(
    criteria: Sequence[Criterion],
    items: Sequence[Mapping[str, Any]],
    *,
    verification: Optional[Mapping[str, Any]] = None,
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> Tuple[List[Criterion], List[Dict[str, str]]]:
    """Re-verify PASSED criteria on final reply; downgrade unsupported or disputed ones.

    Returns ``(updated_criteria, downgraded)`` where each downgraded entry has
    ``{"id": criterion_id, "reason": "artifact_mismatch" | "review_dispute" | "unsupported_evidence"}``.
    Keeping a numeric value in ``runtime`` does NOT clear an unresolved dispute here.
    """
    has_mismatch = bool(isinstance(verification, Mapping) and verification.get("mismatches"))
    disputed_result_ids = set()
    disputed_review_ids = set()
    if isinstance(verification, Mapping):
        for disp in (verification.get("disputes") or ()):
            if isinstance(disp, Mapping):
                if disp.get("result_id"):
                    disputed_result_ids.add(str(disp["result_id"]))
                if disp.get("review_id"):
                    disputed_review_ids.add(str(disp["review_id"]))
    downgraded: List[Dict[str, str]] = []
    updated: List[Criterion] = []
    for item in criteria:
        if not isinstance(item, Criterion):
            continue
        if item.state == PASSED:
            ev_text = str(item.evidence or "")
            cites_dispute = bool(
                any(rid in ev_text for rid in disputed_result_ids)
                or any(rev_id in ev_text for rev_id in disputed_review_ids)
            )
            reason = ""
            if has_mismatch:
                reason = "artifact_mismatch"
            elif cites_dispute:
                reason = "review_dispute"
            elif not evidence_supported(
                item.evidence,
                items,
                session_id=session_id,
                measure_store=measure_store,
                review_store=review_store,
                conflicts=conflicts,
                page_revision=page_revision,
            ):
                reason = "unsupported_evidence"
            if reason:
                item.state = PENDING
                item.evidence = ""
                downgraded.append({"id": item.id, "reason": reason})
        updated.append(item)
    return updated, downgraded


__all__ = [
    "FORBIDDEN_EVIDENCE",
    "NO_RECORD_ERROR_CODES",
    "add_evidence",
    "current_evidence",
    "digest_value",
    "evaluate_goal_reply_criteria",
    "evaluate_update_goal",
    "evidence_supported",
    "format_dispute_notice",
    "goal_artifacts",
    "receipt_facts",
    "receipt_refs",
    "record_error",
    "sha256_file",
    "verify_turn_outcomes",
]
