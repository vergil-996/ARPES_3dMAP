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


def evidence_ref_id(item: Mapping[str, Any]) -> str:
    """Stable host-issued reference ID for one accepted evidence receipt."""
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


def _item_refs(item: Mapping[str, Any]) -> List[str]:
    refs: List[str] = []
    ev_id = item.get("ev_id")
    if isinstance(ev_id, str) and ev_id.strip():
        refs.append(ev_id.strip())
    if item.get("ref"):
        val = str(item["ref"]).strip()
        if val and val not in refs:
            refs.append(val)
    for r in (item.get("refs") or ()):
        val = str(r).strip()
        if val and val not in refs:
            refs.append(val)
    facts = item.get("facts")
    if isinstance(facts, Mapping):
        for key in ("result_page_id", "page_id", "result_id", "review_id", "image_id", "filename", "project_id", "view_id"):
            val = facts.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in refs:
                refs.append(val.strip())
    return refs


def _available_evidence_refs(items: Sequence[Mapping[str, Any]]) -> List[str]:
    out: List[str] = []
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        for ref in _item_refs(item):
            if ref not in out:
                out.append(ref)
    return out[:16]


def diagnose_evidence(
    evidence: Any,
    items: Sequence[Mapping[str, Any]],
    *,
    evidence_refs: Sequence[str] = (),
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Return structured diagnosis explaining whether and why evidence is supported.

    Reasons:
    - ``missing_evidence``: neither text nor evidence_refs provided
    - ``forbidden_claim``: bare status words ("done", "已完成", "background started")
    - ``ref_not_found``: cited ref does not exist in current task scope/stores
    - ``object_mismatch``: claim cites object/ref belonging to a different receipt or session
    - ``stale_version``: underlying page revision changed since receipt
    - ``evidence_conflict``: unresolved dispute or negative review status
    - ``missing_fact``: ref exists, but asserted numbers/facts are missing from its receipt
    """
    text = str(evidence or "").strip()
    cited_ev_refs = [str(r).strip() for r in (evidence_refs or ()) if isinstance(r, str) and str(r).strip()]
    avail = _available_evidence_refs(items)
    if not text and not cited_ev_refs:
        return {"supported": False, "reason": "missing_evidence", "missing": ["evidence_refs"], "available_refs": avail}
    if text and not cited_ev_refs:
        normalized = re.sub(r"[\s，。,.；;：:！!、\-–—()（）\[\]【】\"'“”‘’]+", "", text).lower()
        if normalized in FORBIDDEN_EVIDENCE:
            return {"supported": False, "reason": "forbidden_claim", "missing": ["attributed_receipt"], "available_refs": avail}
        pieces = [p for p in re.split(r"[，。,.；;、\s]+", text) if p.strip()]
        if pieces and all(re.sub(r"\s+", "", p).lower() in FORBIDDEN_EVIDENCE for p in pieces):
            return {"supported": False, "reason": "forbidden_claim", "missing": ["attributed_receipt"], "available_refs": avail}

    # Check explicit host-issued evidence_refs first (attributed per-item, no cross-object mixing).
    matched_items: List[Mapping[str, Any]] = []
    if cited_ev_refs:
        by_ref: Dict[str, List[Mapping[str, Any]]] = {}
        for item in items or ():
            if not isinstance(item, Mapping):
                continue
            for r in _item_refs(item):
                by_ref.setdefault(r.lower(), []).append(item)
        missing_refs = [r for r in cited_ev_refs if r.lower() not in by_ref]
        if missing_refs:
            return {
                "supported": False,
                "reason": "ref_not_found",
                "missing": missing_refs[:8],
                "available_refs": avail,
            }
        # Ensure all cited refs resolve cleanly without cross-object conflict.
        for r in cited_ev_refs:
            matched_items.extend(by_ref[r.lower()])
        # Deduplicate matched items by id() preserving order.
        seen_ids = set()
        dedup_items: List[Mapping[str, Any]] = []
        for it in matched_items:
            if id(it) not in seen_ids:
                seen_ids.add(id(it))
                dedup_items.append(it)
        matched_items = dedup_items
        # Verify cited result/review IDs inside matched_items / cited_ev_refs.
        m_store = measure_store or {}
        r_store = review_store or {}
        c_store = conflicts or {}
        my_sid = str(session_id or "")
        for r in cited_ev_refs:
            if _RESULT_ID_RE.fullmatch(r):
                rec = m_store.get(r)
                if rec is not None:
                    if rec.get("session_id") and str(rec.get("session_id")) != my_sid:
                        return {"supported": False, "reason": "object_mismatch", "missing": [r], "available_refs": avail}
                    if (my_sid, r) in c_store:
                        return {"supported": False, "reason": "evidence_conflict", "missing": [r], "available_refs": avail}
                    if callable(page_revision) and rec.get("page_id"):
                        try:
                            live_rev = page_revision(str(rec["page_id"]))
                            if live_rev and str(rec.get("revision") or "") != str(live_rev):
                                return {"supported": False, "reason": "stale_version", "missing": [str(rec["page_id"])], "available_refs": avail}
                        except Exception:
                            pass
            elif _REVIEW_ID_RE.fullmatch(r):
                rev = r_store.get(r)
                if rev is not None:
                    if rev.get("session_id") and str(rev.get("session_id")) != my_sid:
                        return {"supported": False, "reason": "object_mismatch", "missing": [r], "available_refs": avail}
                    if rev.get("status") != "supports":
                        return {"supported": False, "reason": "evidence_conflict", "missing": [r], "available_refs": avail}
                    if callable(page_revision) and rev.get("page_id"):
                        try:
                            live_rev = page_revision(str(rev["page_id"]))
                            if live_rev and str(rev.get("revision") or "") != str(live_rev):
                                return {"supported": False, "reason": "stale_version", "missing": [str(rev["page_id"])], "available_refs": avail}
                        except Exception:
                            pass
        if not text:
            return {"supported": True, "reason": "", "missing": [], "available_refs": avail}
        # Reject cross-object mixing: if text explicitly mentions an object/ref that
        # belongs to another receipt NOT in matched_items, report object_mismatch.
        matched_set = {id(it) for it in matched_items}
        matched_refs_lower = {r.lower() for it in matched_items for r in _item_refs(it)}
        other_refs = {
            r.lower()
            for it in (items or ())
            if isinstance(it, Mapping) and id(it) not in matched_set
            for r in _item_refs(it)
            if r.lower() not in matched_refs_lower
        }
        text_lower = text.lower()
        conflicting = sorted(
            r for r in other_refs
            if len(r) >= 3 and re.search(r"(?<![a-z0-9_])" + re.escape(r) + r"(?![a-z0-9_])", text_lower)
        )
        if conflicting:
            return {
                "supported": False,
                "reason": "object_mismatch",
                "missing": conflicting[:8],
                "available_refs": avail,
            }
        # If text is also provided alongside evidence_refs, verify against those exact matched receipts!
        items_to_check: Sequence[Mapping[str, Any]] = matched_items
    else:
        items_to_check = items or ()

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

    for item in items_to_check:
        if not isinstance(item, Mapping):
            continue
        facts = item.get("facts")
        if isinstance(facts, Mapping):
            facts_corpus.append(facts)
            collect(facts)
        for ref in _item_refs(item):
            refs_all.append(ref)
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
            if rec is None:
                return {"supported": False, "reason": "ref_not_found", "missing": [rid], "available_refs": avail}
            if rec.get("session_id") and str(rec.get("session_id")) != my_sid:
                return {"supported": False, "reason": "object_mismatch", "missing": [rid], "available_refs": avail}
            if (my_sid, rid) in c_store:
                return {"supported": False, "reason": "evidence_conflict", "missing": [rid], "available_refs": avail}
        for rev_id in cited_reviews:
            rev = r_store.get(rev_id)
            if rev is None:
                return {"supported": False, "reason": "ref_not_found", "missing": [rev_id], "available_refs": avail}
            if rev.get("session_id") and str(rev.get("session_id")) != my_sid:
                return {"supported": False, "reason": "object_mismatch", "missing": [rev_id], "available_refs": avail}
            if rev.get("status") != "supports":
                return {"supported": False, "reason": "evidence_conflict", "missing": [rev_id], "available_refs": avail}
        if callable(page_revision):
            for rid in cited_results:
                rec = m_store.get(rid) or {}
                pid = str(rec.get("page_id") or "")
                if pid:
                    try:
                        live_rev = page_revision(pid)
                        if live_rev and str(rec.get("revision") or "") != str(live_rev):
                            return {"supported": False, "reason": "stale_version", "missing": [pid], "available_refs": avail}
                    except Exception:
                        pass
            for rev_id in cited_reviews:
                rev = r_store.get(rev_id) or {}
                pid = str(rev.get("page_id") or "")
                if pid:
                    try:
                        live_rev = page_revision(pid)
                        if live_rev and str(rev.get("revision") or "") != str(live_rev):
                            return {"supported": False, "reason": "stale_version", "missing": [pid], "available_refs": avail}
                    except Exception:
                        pass
        if not facts_corpus and not refs_all and not summaries:
            return {"supported": True, "reason": "", "missing": [], "available_refs": avail}

    if not facts_corpus and not refs_all and not summaries:
        return {"supported": False, "reason": "ref_not_found", "missing": ["attributed_receipt"], "available_refs": avail}

    corpus = {"facts": facts_corpus, "refs": refs_all, "summaries": summaries}
    corpus_text = json.dumps(corpus, ensure_ascii=False, sort_keys=True, default=str).lower()
    ref_tokens = _REF_TOKEN_RE.findall(text)
    if ref_tokens:
        known = [ref.lower() for ref in refs_all]
        missing_tokens = [
            tok for tok in ref_tokens
            if not (tok.lower() in corpus_text or any(tok.lower() in k or k in tok.lower() for k in known))
        ]
        if missing_tokens:
            return {
                "supported": False,
                "reason": "object_mismatch" if cited_ev_refs else "ref_not_found",
                "missing": missing_tokens[:8],
                "available_refs": avail,
            }
        # If ref tokens matched specific item(s), also verify any asserted numbers
        # belong to those exact item(s) — never mix A's success with B's id!
        claim_numbers = _NUMBER_RE.findall(text)
        if claim_numbers:
            tok_lower = {t.lower() for t in ref_tokens}
            scoped_items = [
                it for it in items_to_check
                if isinstance(it, Mapping)
                and any(r.lower() in tok_lower for r in _item_refs(it))
            ]
            if scoped_items:
                scoped_nums: set = set()
                def _collect_scoped(v: Any) -> None:
                    if isinstance(v, Mapping):
                        for x in v.values():
                            _collect_scoped(x)
                    elif isinstance(v, (list, tuple)):
                        for x in v:
                            _collect_scoped(x)
                    elif isinstance(v, bool):
                        return
                    elif isinstance(v, (int, float)):
                        scoped_nums.add(str(v))
                    elif isinstance(v, str):
                        for n in _NUMBER_RE.findall(v):
                            scoped_nums.add(n)
                for sit in scoped_items:
                    _collect_scoped(sit.get("facts") or {})
                    _collect_scoped(sit.get("summary") or "")
                missing_nums = [n for n in claim_numbers if n not in scoped_nums]
                if missing_nums:
                    return {
                        "supported": False,
                        "reason": "missing_fact",
                        "missing": missing_nums[:8],
                        "available_refs": avail,
                    }
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}

    claim_numbers = _NUMBER_RE.findall(text)
    if claim_numbers:
        missing_nums = [number for number in claim_numbers if number not in numbers]
        if missing_nums:
            return {"supported": False, "reason": "missing_fact", "missing": missing_nums[:8], "available_refs": avail}
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}

    identity_values = set()
    for ref in refs_all:
        norm_ref = ref.strip().lower()
        if norm_ref:
            identity_values.add(norm_ref)
            if ":" in norm_ref:
                identity_values.add(norm_ref.rsplit(":", 1)[-1])
    for fact_map in facts_corpus:
        if not isinstance(fact_map, Mapping):
            continue
        for key in (
            "result_page_id", "page_id", "result_id", "review_id", "image_id",
            "filename", "project_id", "kind", "fmt", "source_id", "view_id",
        ):
            val = fact_map.get(key)
            if isinstance(val, str) and val.strip():
                norm_val = val.strip().lower()
                identity_values.add(norm_val)
                if key == "kind" and ":" in norm_val:
                    identity_values.add(norm_val.rsplit(":", 1)[-1])
    norm_claim = text.lower()
    if norm_claim in identity_values:
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}
    claim_words = {w.lower() for w in _WORD_RE.findall(text)}
    matched_words = {w for w in claim_words if w in corpus_text}
    if len(matched_words) >= 2:
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}
    if any(w in identity_values for w in claim_words):
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}
    if cited_ev_refs:
        # Caller explicitly provided valid host-issued evidence_refs; preserve text as note.
        return {"supported": True, "reason": "", "missing": [], "available_refs": avail}
    return {"supported": False, "reason": "missing_fact", "missing": ["attributed_fact"], "available_refs": avail}


def evidence_supported(
    evidence: Any,
    items: Sequence[Mapping[str, Any]],
    *,
    evidence_refs: Sequence[str] = (),
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> bool:
    """Return True only when a criterion evidence string or ref is backed by attributed receipts."""
    return bool(
        diagnose_evidence(
            evidence,
            items,
            evidence_refs=evidence_refs,
            session_id=session_id,
            measure_store=measure_store,
            review_store=review_store,
            conflicts=conflicts,
            page_revision=page_revision,
        )["supported"]
    )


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
    scope_version: int = 1,
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Validate an ``update_goal`` tool call without mutating controller state.

    Supports both:
    - Incremental updates via ``updates=[{id, state, evidence, evidence_refs}]``
      or ``incremental=True`` or omitting ``text`` on existing IDs (omitted
      criteria remain untouched with their host-stored definitions).
    - Legacy full ``criteria`` submissions (strictly preserving anti-narrowing
      rejection when any existing criterion is omitted or rewritten).
    """
    old = [item for item in existing_criteria if isinstance(item, Criterion)]
    old_by_id = {item.id: item for item in old}
    has_updates_field = isinstance(args.get("updates"), list) and bool(args.get("updates"))
    raw_specs = args.get("updates") if has_updates_field else (args.get("criteria") or ())
    specs = [item for item in raw_specs if isinstance(item, Mapping)]
    incremental = bool(
        has_updates_field
        or args.get("incremental") is True
        or (specs and any(str(s.get("id") or "").strip() in old_by_id and not str(s.get("text") or "").strip() for s in specs))
    )
    # Reject duplicate IDs in the same update.
    seen_ids: set = set()
    dup_ids: List[str] = []
    for item in specs:
        cid = str(item.get("id") or "").strip()
        if cid:
            if cid in seen_ids:
                dup_ids.append(cid)
            seen_ids.add(cid)
    if dup_ids:
        return {
            "ok": False,
            "error_code": "invalid_arguments",
            "narrowing": sorted(set(dup_ids)),
            "receipt": failure(
                "invalid_arguments",
                reason="duplicate_criterion_id",
                executed=False,
                criteria_ids=sorted(set(dup_ids)),
                next_action="同一提交内不要重复相同的条件 ID。",
            ),
        }

    spec_by_id = {str(item.get("id") or "").strip(): item for item in specs if str(item.get("id") or "").strip()}
    avail_refs = _available_evidence_refs(current_items)
    narrowing: List[str] = []
    unknown_ids: List[str] = []
    if incremental:
        for cid, spec in spec_by_id.items():
            existing = old_by_id.get(cid)
            if existing is None:
                if not str(spec.get("text") or "").strip():
                    unknown_ids.append(cid)
                continue
            provided_text = str(spec.get("text") or "").strip()
            if provided_text and provided_text != existing.text:
                narrowing.append(cid)
    else:
        for criterion in old:
            spec = spec_by_id.get(criterion.id)
            if spec is None or str(spec.get("text") or "").strip() != criterion.text:
                narrowing.append(criterion.id)

    if unknown_ids:
        return {
            "ok": False,
            "error_code": "invalid_arguments",
            "narrowing": unknown_ids,
            "receipt": failure(
                "invalid_arguments",
                reason="unknown_criterion_id",
                executed=False,
                scope_version=int(scope_version or 1),
                criteria_ids=unknown_ids,
                known_ids=[c.id for c in old],
                next_action="请仅提交已登记的条件 ID，或为新条件提供完整 text。",
            ),
        }
    if narrowing:
        example_id = narrowing[0]
        example: Dict[str, Any] = {
            "id": example_id,
            "state": "passed",
            "evidence_refs": avail_refs[:2],
        }
        return {
            "ok": False,
            "error_code": "criteria_narrowed",
            "narrowing": narrowing,
            "receipt": failure(
                "criteria_narrowed",
                executed=False,
                scope_version=int(scope_version or 1),
                criteria_ids=narrowing,
                available_refs=avail_refs[:8],
                minimal_example={"updates": [example], "status": "continue", "reason": "按 id 增量更新状态"},
                next_action=(
                    "不得删除或改写原有验收条件。更新状态时无需重复抄写原文，请改用 "
                    "updates=[{id, state, evidence_refs}] 仅提交变更项。"
                ),
            ),
        }

    new_by_id: Dict[str, Criterion] = {
        c.id: Criterion(c.id, c.text, c.state, c.evidence, list(c.deliverable_ids), str(c.kind or ""))
        for c in old
    } if incremental else {}
    order_ids: List[str] = [c.id for c in old] if incremental else []
    rejected: List[Dict[str, Any]] = []
    progressed_ids: List[str] = []

    for spec in specs:
        cid = str(spec.get("id") or "").strip()
        existing = old_by_id.get(cid)
        text = str(spec.get("text") or "").strip() or (existing.text if existing is not None else "")
        if not cid or not text:
            continue
        state = str(spec.get("state") or (existing.state if existing is not None else PENDING))
        if state not in (PENDING, PASSED, "failed", BLOCKED_CRITERION):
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
        if state == PASSED:
            diag = diagnose_evidence(
                str(spec.get("evidence") or "").strip(),
                current_items,
                evidence_refs=ev_refs,
                session_id=session_id,
                measure_store=measure_store,
                review_store=review_store,
                conflicts=conflicts,
                page_revision=page_revision,
            )
            if not diag["supported"]:
                detail_reason = str(diag.get("reason") or "unsupported_evidence")
                rejected.append({
                    "id": cid,
                    "reason": "missing_evidence" if detail_reason == "missing_evidence" else "unsupported_evidence",
                    "detail_reason": detail_reason,
                    "missing": list(diag.get("missing") or ()),
                    "available_refs": list(diag.get("available_refs") or ())[:8],
                })
                state = PENDING
                evidence = ""
            elif existing is None or existing.state != PASSED:
                progressed_ids.append(cid)
        raw_dids = spec.get("deliverable_ids")
        dids = (
            [str(x).strip()[:64] for x in raw_dids[:16] if isinstance(x, str) and x.strip()]
            if isinstance(raw_dids, (list, tuple))
            else (list(existing.deliverable_ids) if existing is not None else [])
        )
        ckind = str(spec.get("kind") or (existing.kind if existing is not None else "") or "").strip()[:64]
        crit = Criterion(cid, text, state, evidence, dids, ckind)
        if incremental:
            if cid not in new_by_id:
                order_ids.append(cid)
            new_by_id[cid] = crit
        else:
            new_by_id[cid] = crit
            order_ids.append(cid)

    new_criteria: List[Criterion] = [new_by_id[cid] for cid in order_ids if cid in new_by_id]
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
        "scope_version": int(scope_version or 1),
        "affected_ids": [str(s.get("id") or "").strip() for s in specs if str(s.get("id") or "").strip()],
        "criteria": [item.to_dict() for item in new_criteria],
        "rejected": rejected,
        "available_refs": avail_refs[:8],
        "reason": reason,
    }
    if rejected:
        receipt["host_note"] = (
            "部分条件因依据不足保留为 pending；请仅补齐 rejected 中列出的 missing 项或引用 available_refs，"
            "无需重写条件原文。"
        )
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
        "progressed_ids": progressed_ids,
        "affected_ids": receipt["affected_ids"],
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
    "diagnose_evidence",
    "digest_value",
    "evaluate_goal_reply_criteria",
    "evaluate_update_goal",
    "evidence_ref_id",
    "evidence_supported",
    "format_dispute_notice",
    "goal_artifacts",
    "receipt_facts",
    "receipt_refs",
    "record_error",
    "sha256_file",
    "verify_turn_outcomes",
]
